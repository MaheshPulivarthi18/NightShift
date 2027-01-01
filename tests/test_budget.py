"""Money is looked at before work starts: fixes warn when it may run out, and checks the sync starts by itself stay
within their own share and wait for the next day. Uses Postgres; GitHub and the models are faked."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete
from web_client import signed_in

from nightshift import budget
from nightshift.config import Settings, get_settings
from nightshift.db import Control, LLMCall, PRCheck, Repo, Task, session_scope
from nightshift.web.app import app
from nightshift.worker import autocheck, planner, prcheck


@pytest.fixture
async def repo(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Repo]:
    """A repo that opted in to automatic checks, on a day with nothing spent."""
    for cap, usd in (("daily_budget_usd", 5.0), ("monthly_budget_usd", 1e6), ("task_budget_usd", 5.0),
                     ("auto_check_daily_budget_usd", 1.5), ("pr_check_budget_usd", 1.5)):  # fmt: skip
        monkeypatch.setattr(get_settings(), cap, usd)
    row = Repo(full_name=f"test-budget/{uuid.uuid4().hex[:8]}", role="maintainer", auto_check=True)
    async with session_scope() as s:
        await s.execute(delete(LLMCall).where(LLMCall.created_at >= budget.day_start()))
        s.add(row)
    yield row
    async with session_scope() as s:
        await s.execute(delete(LLMCall).where(LLMCall.agent == "test_budget"))
        await s.execute(delete(Control))
        await s.execute(delete(Repo).where(Repo.id == row.id))
    autocheck.status.update(paused=None, checked=0)


async def spend(usd: float, run_id: str = "other", **values: Any) -> None:
    async with session_scope() as s:
        s.add(LLMCall(run_id=run_id, agent="test_budget", model="m", cost_usd=usd, **values))


async def checked_pr(repo: Repo, usd: float, *, auto: bool, number: int = 1, **values: Any) -> None:
    run_id = prcheck.prcheck_run_id(repo.id, number)
    async with session_scope() as s:
        s.add(
            PRCheck(repo_id=repo.id, number=number, url="u", head_sha=f"s{number}", run_id=run_id, auto=auto, **values)
        )
    await spend(usd, run_id)


@pytest.fixture
def incoming(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Three open PRs on the repo; the list fills with the ones that get checked."""
    checked: list[int] = []

    async def pulls(full_name: str) -> list[dict[str, Any]]:
        if full_name != repo.full_name:
            return []
        user = {"login": "al", "type": "User"}
        return [
            {"number": n, "html_url": f"https://github.com/o/r/pull/{n}", "user": user, "head": {"sha": f"s{n}"}}
            for n in (3, 2, 1)
        ]

    async def check(url: str, run_id: str | None = None, *, auto: bool = False) -> None:
        number = int(url.rsplit("/", 1)[1])
        checked.append(number)
        await checked_pr(repo, 0.7, auto=True, number=number, status="done")

    monkeypatch.setattr(autocheck, "open_pulls", pulls)
    monkeypatch.setattr(prcheck, "check_pr", check)
    return checked


def test_a_day_has_room_for_a_task_at_its_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("DAILY", "TASK", "AUTO_CHECK_DAILY"):
        monkeypatch.delenv(f"NIGHTSHIFT_{name}_BUDGET_USD", raising=False)
    defaults = Settings(_env_file=None)  # type: ignore[call-arg]
    assert defaults.daily_budget_usd >= defaults.task_budget_usd >= max(planner.SIZE_COST.values())
    assert defaults.pr_check_budget_usd <= defaults.auto_check_daily_budget_usd < defaults.daily_budget_usd


async def test_automatic_checks_stop_at_their_own_share(repo: Repo, incoming: list[int]) -> None:
    status = await autocheck.autocheck_once()
    assert incoming == [3, 2]  # $1.40 of $1.50: no room for another
    assert "$1.50 for today is used" in status["paused"] and status["error"] is None
    assert (await budget.left())[0] == pytest.approx(3.6)  # the rest of the day's money is still there for fixes
    async with session_scope() as s:  # the next day
        for call in (await s.execute(LLMCall.__table__.select())).all():
            await s.execute(LLMCall.__table__.update().where(LLMCall.id == call.id)
                            .values(created_at=call.created_at - timedelta(days=1)))  # fmt: skip
    status = await autocheck.autocheck_once()
    assert incoming == [3, 2, 1] and status["paused"] is None


async def test_checks_you_start_do_not_use_the_automatic_share(repo: Repo, incoming: list[int]) -> None:
    await checked_pr(repo, 1.4, auto=False, number=9)
    assert await budget.auto_checks_left() == 1.5


async def test_nothing_is_checked_when_the_day_is_spent_or_calls_are_blocked(repo: Repo, incoming: list[int]) -> None:
    await spend(4.9)
    assert "only $0.10 is left today" in (await autocheck.autocheck_once())["paused"]
    async with session_scope() as s:
        await s.merge(Control(id=1, killed=True))
    assert (await autocheck.autocheck_once())["paused"] == "model calls are blocked"
    assert incoming == []  # left for later, not saved as half-done checks
    async with signed_in(app) as c:
        assert (await c.get("/api/sync")).json()["checks_paused"] == "model calls are blocked"


async def test_a_check_cut_off_by_a_cap_or_the_kill_switch_is_made_again(repo: Repo, incoming: list[int]) -> None:
    await checked_pr(repo, 0, auto=True, number=1, status="failed", error="KillSwitchActive: on")
    await checked_pr(repo, 0, auto=True, number=2, status="failed", error="BudgetExceeded: Daily budget reached")
    await checked_pr(repo, 0, auto=True, number=3, status="failed", error="SandboxError: clone failed")
    await autocheck.autocheck_once()
    assert incoming == [2, 1]


@pytest.mark.parametrize(("auto", "cap"), [(True, 0.5), (False, 1.5)])
async def test_an_automatic_check_may_not_pass_the_share(
    repo: Repo, auto: bool, cap: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    await checked_pr(repo, 1.0, auto=True, number=8)
    caps: list[float] = []

    class Stop(Exception):
        pass

    def gateway(run_id: str, repo_id: int, *, run_budget_usd: float) -> None:
        caps.append(run_budget_usd)
        raise Stop

    async def pull(url: str) -> prcheck.PullRequest:
        return prcheck.PullRequest.model_construct(
            repo=repo.full_name, number=5, url=url, title="t", author="al", head_sha="s5", state="open"
        )

    monkeypatch.setattr(prcheck, "fetch_pull", pull)
    monkeypatch.setattr(prcheck, "LLMGateway", gateway)
    with pytest.raises(Stop):
        await prcheck.check_pr("u", auto=auto)
    assert caps == [pytest.approx(cap)]


async def test_a_fix_warns_before_it_runs_when_money_may_run_out(repo: Repo) -> None:
    async with session_scope() as s:
        task = Task(repo_id=repo.id, issue_number=1, status="planned", base_commit="c", issue={"title": "T"},
                    plan={"size": "medium", "markdown": "# Plan"})  # fmt: skip
        s.add(task)
    async with signed_in(app) as c:
        shown = (await c.get(f"/api/tasks/{task.id}")).json()
        assert shown["budget_warning"] is None and shown["limits"]["usd"] == 5.0
        await spend(0.5, task.run_id)  # planning: part of what the task was expected to cost
        await spend(3.5)
        warning = (await c.get(f"/api/tasks/{task.id}")).json()["budget_warning"]
        assert "about $2.00 more" in warning and "$1.00 is left today (cap $5.00, resets at 00:00 UTC)" in warning
        assert (await c.get("/api/overview")).json()["caps"]["today"] == 5.0


async def test_the_tightest_limit_is_the_one_named(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "for this task (cap $5.00)" in str(await budget.run_warning("large", 5.0, 4.9))
    monkeypatch.setattr(get_settings(), "monthly_budget_usd", 0.1)
    assert "this month (cap $0.10)" in str(await budget.run_warning("small", 1.0, 0.0))
