"""Publishing again after it failed half way finishes the job, and two publishes at once open one pull request.
Git is real (local repositories stand in for upstream and the fork); `gh` is faked; the gate tests use Postgres."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete

from nightshift.config import get_settings
from nightshift.db import Repo, Task, session_scope
from nightshift.worker import feedback, publish
from nightshift.worker import task as worker
from nightshift.worker.feedback import ReviewComment
from nightshift.worker.verify import FixCheck

DIFF = "--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-y = 1\n+y = 2\n"
REVISED = "--- a/b.py\n+++ b/b.py\n@@ -1 +1,2 @@\n-y = 1\n+y = 2\n+z = 3\n"
OTHER = "--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-y = 1\n+y = 99\n"
BRANCH = "nightshift/3-fix"
real_run = publish._run


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class GitHub:
    """Upstream and the operator's fork on disk, and the few `gh` commands publishing uses."""

    def __init__(self, root: Path) -> None:
        self.upstream, self.fork, self.root = root / "upstream", root / "fork.git", root
        self.upstream.mkdir()
        _git(self.upstream, "init", "-q", "-b", "main")
        (self.upstream / "a.py").write_text("x = 1\n")
        (self.upstream / "b.py").write_text("y = 1\n")
        _git(self.upstream, "add", "-A")
        _git(self.upstream, "commit", "-qm", "base")
        self.base = _git(self.upstream, "rev-parse", "HEAD")
        _git(root, "clone", "-q", "--bare", str(self.upstream), str(self.fork))
        self.prs: list[dict[str, Any]] = []
        self.fail: dict[str, int] = {}  # a gh command -> how many more times it fails
        self.lose_answer = False  # `pr create` opens the PR, but its answer never arrives
        self.comments: list[str] = []

    def tip(self) -> str:
        return _git(self.fork, "rev-parse", BRANCH)

    def pushed(self) -> bool:
        return bool(_git(self.fork, "branch", "--list", BRANCH))

    async def run(self, *args: str, cwd: Path | None = None, stdin: str | None = None, check: bool = True) -> str:
        if args[0] != "gh":
            return await real_run(*args, cwd=cwd, stdin=stdin, check=check)
        command = " ".join(args[1:3])
        if self.fail.get(command):
            self.fail[command] -= 1
            raise publish.PublishError(f"`gh {command}` failed: HTTP 502")
        option = dict(zip(args, args[1:], strict=False))
        if command == "repo view":
            return f"{self.fork}\n"
        if command == "pr create":
            pr = {"url": f"https://github.com/o/r/pull/{len(self.prs) + 1}", "state": "OPEN", "headRefOid": self.tip(),
                  "headRepositoryOwner": {"login": "me"}, "title": option["--title"], "body": stdin}  # fmt: skip
            self.prs.append(pr)
            if self.lose_answer:
                self.lose_answer = False
                raise publish.PublishError("`gh pr create` failed: connection reset")
            return f"{pr['url']}\n"
        if command == "pr list":
            return json.dumps([p for p in self.prs if option["--head"] == BRANCH])
        if command == "pr edit":
            self.prs[-1] |= {"body": stdin} | ({"title": option["--title"]} if "--title" in option else {})
        if command == "pr comment":
            self.comments.append(stdin or "")
            return "https://github.com/o/r/pull/1#c\n"
        if command == "api -X":
            self.comments.append(args[-1])
            return json.dumps({"html_url": "https://github.com/o/r/pull/1#t"})
        return ""


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> GitHub:
    for who in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{who}_NAME", "me")
        monkeypatch.setenv(f"GIT_{who}_EMAIL", "me@example.com")
    gh = GitHub(tmp_path)

    async def fresh(*_: Any) -> list[str]:
        return []

    monkeypatch.setattr(publish, "_run", gh.run)
    monkeypatch.setattr(feedback, "_run", gh.run)
    monkeypatch.setattr(publish, "freshness", fresh)
    monkeypatch.setattr(publish, "open_prs_warning", fresh)
    monkeypatch.setattr(get_settings(), "github_login", "Me")
    return gh


async def _publish(gh: GitHub, diff: str = DIFF, message: str = "fix: y\n", title: str = "fix: y") -> str:
    """One whole attempt, as Gate 2 makes it: a fresh clone each time."""
    repo = Repo(full_name="o/r")
    task = Task(id=7, issue_number=3, base_commit=gh.base, diff=diff, issue={"title": "fix"}, plan={}, result={})
    prepared = await publish.prepare(repo, task, gh.root / "wd", url=str(gh.upstream), branch=BRANCH)
    await asyncio.sleep(1.1 if gh.pushed() else 0)  # a later commit has another time, so another id
    return await publish.publish(repo, task, prepared, title=title, body="b", message=message)


async def test_a_pr_that_could_not_be_opened_is_opened_on_the_next_try(github: GitHub) -> None:
    github.fail["pr create"] = 1
    with pytest.raises(publish.PublishError, match="publish again"):
        await _publish(github)
    pushed = github.tip()
    assert await _publish(github) == "https://github.com/o/r/pull/1"
    assert github.tip() == pushed and len(github.prs) == 1  # the branch that was there, not a second commit


async def test_upstream_moving_on_between_tries_does_not_matter(github: GitHub) -> None:
    github.fail["pr create"] = 1
    with pytest.raises(publish.PublishError):
        await _publish(github)
    (github.upstream / "a.py").write_text("x = 2\n")  # a file the fix does not touch
    _git(github.upstream, "commit", "-qam", "moves on")
    assert await _publish(github) == "https://github.com/o/r/pull/1"


async def test_a_pr_that_was_opened_without_our_knowing_is_found(github: GitHub) -> None:
    github.lose_answer = True
    with pytest.raises(publish.PublishError):
        await _publish(github)
    assert await _publish(github, title="fix: y, said better") == "https://github.com/o/r/pull/1"
    assert len(github.prs) == 1 and github.prs[0]["title"] == "fix: y, said better"  # what was approved now


async def test_a_branch_holding_something_else_is_left_alone(github: GitHub) -> None:
    github.fail["pr create"] = 1
    with pytest.raises(publish.PublishError):
        await _publish(github, diff=OTHER)
    theirs = github.tip()
    for changed in ({}, {"diff": OTHER, "message": "fix: another message\n"}):
        with pytest.raises(publish.PublishError, match="another branch name"):
            await _publish(github, **changed)
    assert github.tip() == theirs and not github.prs


async def test_a_pr_closed_since_is_not_opened_again(github: GitHub) -> None:
    await _publish(github)
    github.prs[0]["state"] = "CLOSED"
    with pytest.raises(publish.PublishError, match="already published as .* closed now"):
        await _publish(github)
    assert len(github.prs) == 1


async def test_a_command_that_hangs_is_stopped_and_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(publish, "COMMAND_SECONDS", 0.5)
    late = tmp_path / "late"
    code = f"import time,pathlib; time.sleep(1.5); pathlib.Path({str(late)!r}).touch()"
    with pytest.raises(publish.PublishError, match="no answer"):
        await real_run(sys.executable, "-c", code)
    await asyncio.sleep(1.5)
    assert not late.exists()  # stopped, not left to push or post later


# ---------- through Gate 2 ----------


@pytest.fixture
async def ready(github: GitHub, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[int]:
    name = f"test-retry/{uuid.uuid4().hex[:8]}"
    async with session_scope() as s:
        repo = Repo(full_name=name)
        s.add(repo)
        await s.flush()
        check = FixCheck(passed=True, test_files=["t.py"], source_files=["b.py"]).model_dump()
        pr = {"title": "fix: y", "body": "b", "template_headings": [], "commit_message": "fix: y"}
        task = Task(repo_id=repo.id, issue_number=3, status="ready", base_commit=github.base, issue={"title": "fix"},
                    plan={}, diff=DIFF, result={"check": check, "pr": pr})  # fmt: skip
        s.add(task)
        await s.flush()
        task_id = task.id
    prepare, follow_up = publish.prepare, publish.prepare_follow_up

    async def local(repo: Repo, task: Task, workdir: Path, url: Any = None, branch: str | None = None) -> Any:
        return await prepare(repo, task, workdir, url=str(github.upstream), branch=branch)

    async def local_follow_up(repo: Repo, task: Task, pr: Any, published: str, workdir: Path, url: Any = None) -> Any:
        return await follow_up(repo, task, pr, published, workdir, url=str(github.upstream))

    async def info(*_: Any) -> publish.PullInfo:
        return publish.PullInfo(number=1, url="https://github.com/o/r/pull/1", state="OPEN", head_owner="me",
                                head_branch=BRANCH, head_url=str(github.fork))  # fmt: skip

    monkeypatch.setattr(publish, "prepare", local)
    monkeypatch.setattr(publish, "prepare_follow_up", local_follow_up)
    monkeypatch.setattr(publish, "pull_info", info)
    monkeypatch.setattr(worker, "task_dir", lambda *_: github.root)
    yield task_id
    async with session_scope() as s:
        await s.execute(delete(Repo).where(Repo.full_name == name))


async def _task(task_id: int) -> Task:
    async with session_scope() as s:
        task = await s.get(Task, task_id)
    assert task is not None
    return task


async def test_two_publishes_at_once_open_one_pr(ready: int, github: GitHub) -> None:
    done = await asyncio.gather(*(worker.gate2(ready, confirm=True) for _ in range(3)), return_exceptions=True)
    assert len(github.prs) == 1
    assert [d["url"] for d in done if isinstance(d, dict)] == ["https://github.com/o/r/pull/1"]
    refused = [d for d in done if not isinstance(d, dict)]
    assert len(refused) == 2 and all(isinstance(d, worker.TaskError) and "is published" in str(d) for d in refused)


async def test_a_publish_that_takes_too_long_is_not_waited_for(ready: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from nightshift.db import task_lock

    monkeypatch.setattr(worker, "PUBLISH_WAIT_SECONDS", 1)
    async with task_lock(ready, 1):
        with pytest.raises(worker.TaskError, match="still being published"):
            await worker.gate2(ready, confirm=True)
    assert (await worker.gate2(ready, confirm=True))["published"]  # free again


async def test_a_follow_up_that_failed_after_the_push_finishes_on_the_next_try(ready: int, github: GitHub) -> None:
    await worker.gate2(ready, confirm=True)
    thread = ReviewComment(id="thread:1", kind="thread", author="al", body="Add z", url="u", reply_to=1)
    general = ReviewComment(id="review:2", kind="review", author="bo", body="And say why", url="u")
    texts = {"thread:1": "Added.", "review:2": "Because."}
    async with session_scope() as s:
        task = await s.get(Task, ready)
        assert task is not None
        task.status, task.diff = "ready", REVISED
        task.result = {**task.result, "addressing": [thread.model_dump(), general.model_dump()], "replies": texts}

    github.fail = {"pr comment": 1}  # pushed, the thread answered, then GitHub fails
    with pytest.raises(publish.PublishError):
        await worker.gate2(ready, confirm=True, post_replies=True)
    pushed = github.tip()
    assert (await _task(ready)).status == "ready" and len(github.comments) == 1

    shown = await worker.gate2(ready, confirm=False)
    assert any("already on the pull request" in w for w in shown["warnings"])
    done = await worker.gate2(ready, confirm=True, post_replies=True)
    assert done["published"] and len(done["reply_urls"]) == 2
    assert github.tip() == pushed  # no second commit
    assert len(github.comments) == 2 and "Because." in github.comments[1]  # the thread is not answered twice
    task = await _task(ready)
    assert task.status == "published" and task.result["published_diff"] == REVISED
    assert task.result["addressed"] == ["review:2", "thread:1"] and not task.result.get("replies_sent")
