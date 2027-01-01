"""JSON API for contribution tasks: plan, Gate 1, run, PR draft, claim and Gate 2.

Gate 2 pushes code and opens a PR under the operator's name, so every write is guarded
(web/common.py) and publishing needs an explicit confirm.
"""

from __future__ import annotations

import asyncio
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from nightshift.config import get_settings, model_id
from nightshift.db import LLMCall, Repo, Task, session_scope
from nightshift.health.brief import ai_rules
from nightshift.router import CHOOSABLE, agent_routes, choices
from nightshift.web.common import Guard, model_view, render_markdown
from nightshift.worker import sync, understanding
from nightshift.worker import task as worker
from nightshift.worker.lockfiles import summaries
from nightshift.worker.prcheck import PRCheckError
from nightshift.worker.publish import PublishError

log = structlog.get_logger()
router = APIRouter(prefix="/api")
_jobs: dict[str, asyncio.Task[Any]] = {}

STAGES = {
    "planning": "plan", "planned": "gate1", "approved": "work", "working": "work", "ready": "gate2",
    "published": "done", "rejected": "closed", "needs_operator": "stopped", "failed": "stopped",
}  # fmt: skip


def _background(key: str, coro: Any) -> None:
    if key in _jobs and not _jobs[key].done():
        raise HTTPException(409, "Already running")

    async def job() -> None:
        try:
            await coro
        except Exception as e:  # recorded on the task; keep the server alive
            log.warning("task_job_failed", job=key, error=str(e))

    _jobs[key] = asyncio.create_task(job())


def _md(text: str, repo: str | None = None) -> str:
    return render_markdown(text or "", repo)


def ci_failing(synced: dict[str, Any] | None) -> list[str]:
    s = synced or {}
    ci = s.get("ci") or {}
    return list(ci.get("failed") or ["CI"]) if s.get("pr_state") == "OPEN" and ci.get("state") == "failed" else []


def fixed_open(result: dict[str, Any] | None) -> bool:
    res = result or {}
    s = res.get("sync") or {}
    return s.get("pr_state") == "MERGED" and s.get("issue_open") is True and not res.get("fixed_comment_url")


def _summary(t: Task, r: Repo) -> dict[str, Any]:
    return {
        "id": t.id,
        "repo": r.full_name,
        "issue": t.issue_number,
        "title": t.issue.get("title", ""),
        "status": t.status,
        "stage": STAGES.get(t.status, "stopped"),
        "cost_usd": round(t.cost_usd, 4),
        "error": t.error,
        "busy": f"task-{t.id}" in _jobs and not _jobs[f"task-{t.id}"].done(),
        "archived": t.archived_at is not None,
        # unanswered review feedback on the task's open PR, or replies to the Planner's question on the issue,
        # found by the background sync
        "feedback": len(((t.result or {}).get("sync") or {}).get("open") or [])
        if ((t.result or {}).get("sync") or {}).get("pr_state") == "OPEN"
        or ((t.result or {}).get("sync") or {}).get("kind") == "answers"
        else 0,
        # the CI jobs failing on the task's open PR, from the sync: a red PR waits on its author
        "ci_failing": ci_failing((t.result or {}).get("sync")),
        # the PR merged but its issue is still open: a "fixed by" comment is offered
        "fixed_open": fixed_open(t.result),
        # GitHub's merge state of the open PR: BEHIND offers Update branch, DIRTY means conflicts
        "merge_state": ((t.result or {}).get("sync") or {}).get("merge_state"),
        # days its open PR has gone without a word, when nothing on it waits on you
        "quiet_days": sync.quiet_days((t.result or {}).get("sync")) if t.status == "published" else None,
        # a plan that asks the maintainers first, and whether the question is posted
        "asking": t.status == "planned" and not (t.plan or {}).get("actionable", True),
        "asked": str((t.result or {}).get("claim_url") or "").startswith("http"),
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
    }


@router.get("/tasks")
async def list_tasks(archived: bool = False) -> list[dict[str, Any]]:
    """The board's tasks; `archived=true` lists the archived ones instead."""
    await worker.mark_stale_runs()
    cond = Task.archived_at.is_not(None) if archived else Task.archived_at.is_(None)
    async with session_scope() as s:
        rows = (await s.execute(select(Task, Repo).join(Repo).where(cond).order_by(Task.id.desc()).limit(200))).all()
    return [_summary(t, r) for t, r in rows]


class Archive(BaseModel):
    archived: bool = True


@router.post("/tasks/{task_id}/archive", dependencies=[Guard])
async def archive(task_id: int, body: Archive) -> dict[str, Any]:
    try:
        await worker.archive(task_id, body.archived)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    return await get_task(task_id)


async def _model_choices() -> dict[str, Any]:
    """For Gate 1: per choosable agent, the model the router would try first and the ones to pick from."""
    out: dict[str, Any] = {}
    for agent in CHOOSABLE:
        first = (await agent_routes(agent))[0]
        out[agent] = {
            "default": first.info.id,
            "why": first.why,
            "options": [model_view(m) for m in await choices(agent)],
        }
    return out


async def _models_used(run_id: str) -> list[dict[str, Any]]:
    """Which models each agent used in this task, in order, with what they cost (from the ledger)."""
    async with session_scope() as s:
        rows = (
            await s.execute(
                select(LLMCall.agent, LLMCall.model, LLMCall.cost_usd, LLMCall.error)
                .where(LLMCall.run_id == run_id)
                .order_by(LLMCall.id)
            )
        ).all()
    agents: dict[str, dict[str, Any]] = {}
    for agent, name, cost, error in rows:
        model = model_id(name)  # rows from before OpenRouter ids say e.g. claude-sonnet-5-5
        a = agents.setdefault(agent, {"agent": agent, "models": [], "failed": [], "cost_usd": 0.0})
        if model not in a["models"]:
            a["models"].append(model)
        if error and model not in a["failed"]:
            a["failed"].append(model)
        a["cost_usd"] = round(a["cost_usd"] + (cost or 0), 4)
    return list(agents.values())


@router.get("/tasks/{task_id}")
async def get_task(task_id: int) -> dict[str, Any]:
    await worker.mark_stale_runs()
    try:
        t, r = await worker.load_task(task_id)
    except worker.TaskError as e:
        raise HTTPException(404, str(e)) from e
    res = t.result or {}
    pr = res.get("pr")
    return {
        "models": await _models_used(t.run_id),
        "chosen_models": t.plan.get("models") or {},
        "model_choices": await _model_choices() if t.status == "planned" else None,
        **_summary(t, r),
        "issue_url": t.issue.get("url"),
        "run_id": t.run_id,
        "limits": {"usd": get_settings().task_budget_usd, "minutes": get_settings().task_minutes},
        "budget_warning": await worker.budget_warning(t) if t.status in ("planned", "approved") else None,
        "base_commit": t.base_commit,
        "note": t.note,
        "plan_html": _md(t.plan.get("markdown", ""), r.full_name),
        "setup_commands": t.plan.get("setup_commands", []),
        "test_commands": t.plan.get("test_commands", []),
        "claim_comment": t.plan.get("claim_comment", ""),
        "actionable": t.plan.get("actionable") is not False,
        "claim_url": res.get("claim_url"),
        "fixed_comment": worker.fixed_text(t) if fixed_open(res) else "",
        "replies": ((res.get("sync") or {}).get("open") or [])
        if (res.get("sync") or {}).get("kind") == "answers"
        else [],
        "baseline": res.get("baseline", []),
        "timing": res.get("timing"),
        # the change as a checkout on your disk, and whether you edited it since it was checked
        "worktree": {"path": res["worktree"]["path"], "edited": bool(await worker.handmade(r.full_name, t))}
        if res.get("worktree")
        else None,  # setup and baseline seconds: not counted in the Coder's time
        "check": res.get("check"),
        "understanding": understanding.view(res),
        "ai_rules": ai_rules(understanding.pr_rules(res.get("brief", ""))),
        "checks": res.get("checks", []),
        "permission": res.get("permission") if t.status == "needs_operator" else None,
        # Earlier attempts, kept when the task was revised; where the next run picks up, if it continues
        "attempts": res.get("attempts", []),
        "resume": {k: res["resume"][k] for k in ("stopped_at", "todo")} if res.get("resume") else None,
        "can_continue": bool(t.diff or res.get("partial_diff")),
        "context_check": res.get("context_check"),
        "reviews": [
            {
                "round": rv["round"],
                "verdict": rv["verdict"],
                "html": _md(rv["markdown"]),
                "model": rv.get("model"),
                "warning": rv.get("warning"),
            }
            for rv in res.get("reviews", [])
        ],
        "diff": t.diff or res.get("partial_diff") or "",
        "lock_summaries": summaries(t.diff or res.get("partial_diff") or ""),
        "pr": {"title": pr["title"], "html": _md(pr["body"], r.full_name), "commit": pr["commit_message"]}
        if pr
        else None,
        "pr_url": res.get("pr_url"),
        "coder_steps": res.get("coder_steps"),
    }


class NewTask(BaseModel):
    repo: str = Field(pattern=r"^[\w.-]+/[\w.-]+$")
    issue: int = Field(gt=0)
    base: str | None = None
    note: str = Field(default="", max_length=4000)  # the developer's instruction to the Planner


@router.post("/tasks", status_code=202, dependencies=[Guard])
async def new_task(body: NewTask) -> dict[str, str]:
    """Checks the issue at once (exists, still free), then plans in the background."""
    try:
        current, _, _, moved = await worker.precheck(body.repo, body.issue)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    body.repo = current
    planning = worker.plan_task(body.repo, body.issue, base=body.base or None, note=body.note)
    _background(f"plan-{body.repo}-{body.issue}", planning)
    return {"status": "planning", "repo": current, "note": moved or ""}


class Decision(BaseModel):
    approve: bool
    note: str | None = None
    setup_commands: list[str] = []
    test_commands: list[str] = []
    models: dict[str, str] = {}  # agent -> model to try first (router.CHOOSABLE)


@router.post("/tasks/{task_id}/decision", dependencies=[Guard])
async def decide(task_id: int, body: Decision) -> dict[str, Any]:
    try:
        await worker.decide(task_id, body.approve, body.note, models=body.models,
                            setup_commands=body.setup_commands, test_commands=body.test_commands)  # fmt: skip
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    return await get_task(task_id)


@router.post("/tasks/{task_id}/run", status_code=202, dependencies=[Guard])
async def run(task_id: int) -> dict[str, str]:
    t, _ = await worker.load_task(task_id)
    if t.status != "approved":
        raise HTTPException(409, f"Task is {t.status}; only an approved plan can run.")
    _background(f"task-{task_id}", worker.run_task(task_id))
    return {"status": "working"}


class Revision(BaseModel):
    note: str
    latest: bool = False
    setup_commands: list[str] = []
    test_commands: list[str] = []
    run: bool = True
    mode: worker.Mode = "continue"  # pick up where the last attempt stopped, or "restart" from the plan


@router.post("/tasks/{task_id}/revise", dependencies=[Guard])
async def revise(task_id: int, body: Revision) -> dict[str, Any]:
    """Send a ready or stopped task back with a correction (optionally on the latest commit), and run it."""
    try:
        await worker.revise(
            task_id, body.note, body.setup_commands or None, body.test_commands or None, body.latest, body.mode
        )
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    if body.run:
        _background(f"task-{task_id}", worker.run_task(task_id))
    return await get_task(task_id)


class Replan(BaseModel):
    answer: str = Field(min_length=1, max_length=4000)  # the developer's answer to the Planner's questions


@router.post("/tasks/{task_id}/replan", status_code=202, dependencies=[Guard])
async def replan(task_id: int, body: Replan) -> dict[str, str]:
    """Plan the issue again with the developer's answer to the Planner's questions, and the issue's newest
    comments. The old plan is hidden, so the repo's list keeps one item for the issue."""
    try:
        task, repo = await worker.load_task(task_id)
        if task.status not in ("planned", "rejected", "failed"):
            raise worker.TaskError(f"Task {task_id} is {task.status}: only a plan can be planned again.")
        current, _, _, _ = await worker.precheck(repo.full_name, task.issue_number)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    asked = "\n".join(f"- {q}" for q in task.plan.get("questions") or [])
    note = "\n\n".join(filter(None, [
        task.plan.get("planning_note") or "",
        f"In an earlier plan you asked:\n{asked}" if asked else "",
        f"The developer answers: {body.answer.strip()}",
    ]))  # fmt: skip
    await worker.archive(task_id, True)
    _background(f"plan-{current}-{task.issue_number}", worker.plan_task(current, task.issue_number, note=note))
    return {"status": "planning", "repo": current}


class Confirm(BaseModel):
    confirm: bool = False


class FixedIn(BaseModel):
    confirm: bool = False
    text: str | None = Field(default=None, max_length=5000)
    dismiss: bool = False


@router.post("/tasks/{task_id}/fix-ci", dependencies=[Guard])
async def fix_ci(task_id: int) -> dict[str, Any]:
    """Revise a published task from its PR's failing CI, and run it."""
    try:
        await worker.fix_ci(task_id)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    _background(f"task-{task_id}", worker.run_task(task_id))
    return await get_task(task_id)


@router.post("/tasks/{task_id}/update-branch", dependencies=[Guard])
async def update_branch(task_id: int, body: Confirm) -> dict[str, str]:
    try:
        return {"result": await worker.update_branch(task_id, confirm=body.confirm)}
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    except PublishError as e:
        raise HTTPException(502, f"GitHub refused: {e}") from e


@router.post("/tasks/{task_id}/fixed-comment", dependencies=[Guard])
async def fixed_comment(task_id: int, body: FixedIn) -> dict[str, str]:
    """The issue's fix is merged and the issue is still open: post a "fixed by" comment, or drop the offer."""
    try:
        return {"result": await worker.fixed_comment(task_id, confirm=body.confirm, text=body.text,
                                                     dismiss=body.dismiss)}  # fmt: skip
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    except PublishError as e:
        raise HTTPException(502, str(e)) from e


class Fresh(BaseModel):
    fresh: bool = False  # a new set of questions


@router.post("/tasks/{task_id}/claim", dependencies=[Guard])
async def claim(task_id: int, body: Confirm) -> dict[str, str]:
    try:
        return {"result": await worker.claim(task_id, confirm=body.confirm)}
    except (worker.TaskError, PublishError) as e:
        raise HTTPException(409, str(e)) from e


@router.get("/tasks/{task_id}/feedback")
async def task_feedback(task_id: int) -> list[dict[str, Any]]:
    """The open review feedback on the task's PR (read from GitHub on request, not on every poll)."""
    try:
        return [c.model_dump() | {"suggested": c.suggested} for c in await worker.review_feedback(task_id)]
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e


class Address(BaseModel):
    comment_ids: list[str] = []
    note: str = Field(default="", max_length=4000)


@router.post("/tasks/{task_id}/address", dependencies=[Guard])
async def address(task_id: int, body: Address) -> dict[str, Any]:
    """Revise the task to address the chosen comments, and start the run."""
    try:
        await worker.address_review(task_id, body.comment_ids, body.note)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    _background(f"task-{task_id}", worker.run_task(task_id))
    return await get_task(task_id)


class ReplyDraft(BaseModel):
    comment_ids: list[str]


@router.post("/tasks/{task_id}/replies/draft", dependencies=[Guard])
async def draft_replies(task_id: int, body: ReplyDraft) -> list[dict[str, Any]]:
    """Replies to comments that ask no code change, drafted without a run. Nothing is posted."""
    try:
        return await worker.draft_reply_only(task_id, body.comment_ids)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e


class ReplyPost(BaseModel):
    replies: dict[str, str]


@router.post("/tasks/{task_id}/replies/post", dependencies=[Guard])
async def post_replies(task_id: int, body: ReplyPost) -> dict[str, list[str]]:
    """Post the approved replies with the operator's GitHub login."""
    try:
        return {"posted": await worker.post_reply_only(task_id, body.replies)}
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e


class FromPR(BaseModel):
    url: str = Field(max_length=300)


@router.post("/tasks/from-pr", dependencies=[Guard])
async def from_pr(body: FromPR) -> dict[str, Any]:
    """A task for a PR of yours that NightShift did not open, so its feedback can be addressed here."""
    try:
        task = await worker.task_from_pr(body.url)
    except (worker.TaskError, PRCheckError, PublishError) as e:
        raise HTTPException(409, str(e)) from e
    return await get_task(task.id)


class Attach(BaseModel):
    url: str = Field(max_length=300)


@router.post("/tasks/{task_id}/attach", dependencies=[Guard])
async def attach(task_id: int, body: Attach) -> dict[str, Any]:
    """Link a PR opened by hand: the task becomes published, and revisions follow up on that PR."""
    try:
        await worker.attach_pr(task_id, body.url)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    return await get_task(task_id)


class Publish(BaseModel):
    confirm: bool = False
    title: str | None = Field(default=None, max_length=300)
    body: str | None = Field(default=None, max_length=60_000)
    commit_message: str | None = Field(default=None, max_length=10_000)
    attribution: str | None = Field(default=None, max_length=200)  # "" leaves it out
    branch: str | None = Field(default=None, max_length=120)
    remember: bool = False  # keep the attribution and branch prefix for this repo
    replies: dict[str, str] | None = None  # follow-up: the operator's edits to the drafted replies, by comment id
    post_replies: bool = False  # follow-up: post the replies after pushing


class PermissionIn(BaseModel):
    allow: bool  # keep the regenerated files the Coder asked about, or have them restored


@router.post("/tasks/{task_id}/permission", dependencies=[Guard])
async def permission(task_id: int, body: PermissionIn) -> dict[str, Any]:
    """Answer the Coder's question about regenerated files, then continue the run from where it stopped."""
    try:
        await worker.answer_permission(task_id, body.allow)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e
    _background(f"task-{task_id}", worker.run_task(task_id))
    return await get_task(task_id)


class Answers(BaseModel):
    answers: list[str]


@router.post("/tasks/{task_id}/understanding", dependencies=[Guard])
async def understanding_questions(task_id: int, body: Fresh) -> dict[str, Any]:
    """The understanding check's questions about this change (written on the first call, or with `fresh`)."""
    try:
        return await understanding.ask(task_id, fresh=body.fresh)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/tasks/{task_id}/understanding/answers", dependencies=[Guard])
async def understanding_answers(task_id: int, body: Answers) -> dict[str, Any]:
    """Grade the contributor's answers; every attempt is kept on the task."""
    try:
        return await understanding.answer(task_id, body.answers)
    except worker.TaskError as e:
        raise HTTPException(409, str(e)) from e


@router.post("/tasks/{task_id}/publish", dependencies=[Guard])
async def publish(task_id: int, body: Publish) -> dict[str, Any]:
    """Gate 2. Without confirm: freshness, a dry run on the current upstream branch, and exactly what
    would be published. Edits to the title, body, commit message, attribution or branch are kept."""
    edits = body.model_dump(include=set(worker.GATE2_EDITS), exclude_none=True)
    try:
        return await worker.gate2(
            task_id, confirm=body.confirm, edits=edits, remember=body.remember, replies=body.replies,
            post_replies=body.post_replies,
        )  # fmt: skip
    except (worker.TaskError, PublishError) as e:
        raise HTTPException(409, str(e)) from e
