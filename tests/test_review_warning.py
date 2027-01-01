"""Publish says when the review is worth less than it looks: another model stepped in for the reviewer, the
reviewer is from the Coder's own vendor, or nobody reviewed the change. It warns and never blocks.
The run tests use Postgres; the sandbox and the models are fakes."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete

from nightshift.config import OPUS, SOL, SONNET, TERRA, get_settings
from nightshift.db import Repo, RunEvent, Task, session_scope
from nightshift.llm import AgentOutputError, ModelAPIError, ModelRefused
from nightshift.worker import publish, reviewer
from nightshift.worker import task as worker
from nightshift.worker.coder import CoderRun
from nightshift.worker.verify import CommandResult, FixCheck, step

OK = CommandResult(command="pytest", ok=True, exit_code=0, timed_out=False, seconds=1, tail="")
ISSUE = {"number": 7, "title": "add", "body": "", "state": "open", "author": "o", "labels": [], "assignees": [],
         "comments": [], "linked_prs": [], "url": "https://github.com/o/r/issues/7"}  # fmt: skip
PLAN = {"markdown": "# Plan", "setup_commands": [], "test_commands": ["pytest"], "size": "small",
        "files_to_change": [{"path": "calc.py", "why": "the bug"}],
        "test_plan": {"targeted_command": "pytest tests/test_calc.py"}}  # fmt: skip
DIFF = "--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-a - b\n+a + b\n"
APPROVED = reviewer.Review(verdict="approve", summary="Good.", solves_issue=True, test_reproduces_issue=True,
                           related=[], issues=[])  # fmt: skip
CHANGES = APPROVED.model_copy(update={"verdict": "changes_needed", "summary": "Not yet."})


@pytest.mark.parametrize(
    ("model", "failed", "coder", "chosen"),
    [
        (SOL, [], SONNET, None),  # the usual reviewer
        (TERRA, [], SONNET, None),  # the follow-up model, as configured
        (SOL, [TERRA], SONNET, None),  # the follow-up model failed: the reviewer's own first choice is no loss
        (OPUS, [], SONNET, OPUS),  # the operator picked it at Gate 1, knowing the Coder's model
        ("", [], SONNET, None),  # a review kept before models were recorded
    ],
)
def test_a_review_as_expected_says_nothing(model: str, failed: list[str], coder: str, chosen: str | None) -> None:
    assert reviewer.fallback_warning(model, failed, coder, chosen) is None


def test_the_follow_up_model_is_skipped_when_it_shares_the_coders_vendor() -> None:
    assert reviewer.followup_model(1, SONNET) is None  # the first round is the reviewer's own
    assert reviewer.followup_model(2, SONNET) == TERRA
    assert reviewer.followup_model(2, SOL) is None  # the ladder then puts OpenAI last


def test_a_fallback_names_both_models_and_a_shared_vendor() -> None:
    both = reviewer.fallback_warning(SONNET, [SOL], OPUS, None) or ""
    assert f"reviewed by {SONNET} because {SOL} was not available" in both
    assert OPUS in both and "not an independent review" in both
    other = reviewer.fallback_warning("google/gemini", [SOL], SONNET, None) or ""
    assert "google/gemini" in other and "independent" not in other


def test_the_same_vendor_is_said_without_a_failed_call() -> None:
    # Sol gone from OpenRouter: the router skips it, so no call fails
    text = reviewer.fallback_warning(SONNET, [], SONNET, None) or ""
    assert "not an independent review" in text and "because" not in text


def test_a_choice_at_gate_1_that_was_not_used_is_said() -> None:
    assert "x/y was not available" in (reviewer.fallback_warning(SOL, ["x/y"], SONNET, "x/y") or "")
    assert "x/y was not available" in (reviewer.fallback_warning(SOL, [], SONNET, "x/y") or "")


@pytest.fixture
async def approved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    monkeypatch.setattr(get_settings(), "reports_dir", str(tmp_path))
    name = f"test-review/{uuid.uuid4().hex[:8]}"
    async with session_scope() as s:
        repo = Repo(full_name=name)
        s.add(repo)
        await s.flush()
        t = Task(repo_id=repo.id, issue_number=7, status="approved", base_commit="abc", plan=PLAN, result={},
                 issue=ISSUE)  # fmt: skip
        s.add(t)
        await s.flush()
        task_id = t.id
    yield task_id
    async with session_scope() as s:
        await s.execute(delete(RunEvent).where(RunEvent.run_id == f"task-{task_id}"))
        await s.execute(delete(Repo).where(Repo.full_name == name))


@pytest.fixture
def reviews(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """What the Reviewer does, one entry per round: an error, or (review, its model, the models that failed)."""
    script: list[Any] = []

    class Box:
        async def exec(self, command: str, timeout: float | None = None) -> Any:
            raise AssertionError(f"nothing should run in the sandbox here: {command}")

        async def remove(self) -> None:
            pass

    async def prepare_repo(*_: Any, **__: Any) -> tuple[Box, bool]:
        return Box(), True

    async def run_commands(*_: Any, **__: Any) -> list[CommandResult]:
        return [OK]

    async def work(self: CoderRun, instruction: str, deadline: float) -> None:
        self.model = SONNET
        self.check = FixCheck(passed=True, test_files=["tests/test_calc.py"], source_files=["calc.py"])
        self.checks.append(step("test", True, self.round, 2, "ok"))

    async def review(llm: Any, **_: Any) -> reviewer.Review:
        now = script.pop(0)
        if isinstance(now, Exception):
            llm.last_failed = [SOL, SONNET, OPUS]
            raise now
        out, llm.last_model, llm.last_failed = now
        return out

    async def check_suites(check: FixCheck, *_: Any) -> None:
        check.suites_run = True

    async def nothing(*_: Any, **__: Any) -> Any:
        return None

    async def the_diff(*_: Any, **__: Any) -> str:
        return DIFF

    for name, fake in [("prepare_repo", prepare_repo), ("ensure_env_image", nothing), ("save_recipe", nothing),
                       ("run_commands", run_commands), ("change_context", nothing), ("diff", the_diff),
                       ("draft_pr", nothing), ("keep_in_worktree", nothing),
                       ("check_suites", check_suites)]:  # fmt: skip
        monkeypatch.setattr(worker, name, fake)
    monkeypatch.setattr(worker.archmap, "load_map", nothing)
    monkeypatch.setattr(worker, "change_markdown", lambda *a, **k: ("", 0))
    monkeypatch.setattr(worker.reviewer, "review", review)
    monkeypatch.setattr(CoderRun, "work", work)
    return script


async def test_only_the_last_review_counts(approved: int, reviews: list[Any]) -> None:
    reviews += [(CHANGES, SONNET, [SOL]), (APPROVED, TERRA, [])]
    done = await worker.run_task(approved)
    assert done.status == "ready" and [r["model"] for r in done.result["reviews"]] == [SONNET, TERRA]
    assert done.result["reviews"][0]["warning"] and worker.review_warning(done.result) == []


async def test_gate_2_shows_the_fallback_and_still_publishes(
    approved: int, reviews: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    reviews.append((APPROVED, SONNET, [SOL]))
    await worker.run_task(approved)

    async def none(*_: Any) -> list[str]:
        return []

    async def prepare(*_: Any, **__: Any) -> publish.Prepared:
        return publish.Prepared(workdir="", branch="b", default_branch="main", head="abc", files=["calc.py"], drift=[])

    async def publish_it(*_: Any, **__: Any) -> str:
        return "https://github.com/o/r/pull/1"

    async def unchanged(*_: Any) -> str:
        return ""

    async def pr(*_: Any) -> dict[str, Any]:
        return {"title": "t", "body": "b", "commit_message": "m", "template_headings": []}

    for where, name, fake in [(publish, "freshness", none), (publish, "open_prs_warning", none),
                              (publish, "prepare", prepare),
                              (publish, "publish", publish_it), (worker, "handmade", unchanged),
                              (worker, "draft_pr", pr)]:  # fmt: skip
        monkeypatch.setattr(where, name, fake)
    shown = await worker.gate2(approved, confirm=False)
    assert "not an independent review" in shown["warnings"][0] and not shown["blockers"]
    assert (await worker.gate2(approved, confirm=True))["published"]


@pytest.mark.parametrize("error", [ModelAPIError(503, "down"), ModelRefused("declined"), AgentOutputError("cut off")])
async def test_when_every_reviewer_fails_the_change_is_ready_and_says_so(
    approved: int, reviews: list[Any], error: Exception
) -> None:
    reviews.append(error)
    done = await worker.run_task(approved)
    assert done.status == "ready" and done.result["check"]["suites_run"]  # the full suites still ran
    [warning] = worker.review_warning(done.result)
    assert warning.startswith("Nobody reviewed this change") and SOL in warning
    assert [(c["check"], c["ok"]) for c in done.result["checks"]] == [
        ("test", True),
        ("review", False),
        ("suites", True),
    ]
    point = worker.resume_point(done)  # a later revision does not trip over the missing review
    assert point and "revision note" in point["todo"]


async def test_out_of_credits_still_stops_the_run(approved: int, reviews: list[Any]) -> None:
    reviews.append(ModelAPIError(402, "Insufficient credits"))
    done = await worker.run_task(approved)
    assert done.status == "needs_operator" and "add credits" in (done.error or "")
