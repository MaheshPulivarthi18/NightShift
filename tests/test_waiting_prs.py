"""Your PRs on others' repos: the ones that went quiet are listed, and many open ones on a repo bring a warning.
GitHub is faked; nothing here uses the database."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from nightshift.config import get_settings
from nightshift.github import GitHubError
from nightshift.worker import publish, sync


def _ago(days: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")  # as GitHub writes it


def _pr(**over: Any) -> dict[str, Any]:
    return {"state": "OPEN", "headRefOid": "abc", "mergeStateStatus": "BLOCKED", "createdAt": _ago(40),
            "isDraft": False, "reviewDecision": "REVIEW_REQUIRED", "comments": {"nodes": []},
            "reviews": {"nodes": []}, "commits": {"nodes": []}, **over}  # fmt: skip


def test_the_last_word_is_the_newest_comment_review_or_commit() -> None:
    assert sync._last_activity(_pr()) == _pr()["createdAt"]
    comment, review, commit = _ago(30), _ago(20), _ago(10)
    pr = _pr(comments={"nodes": [{"createdAt": comment}]}, reviews={"nodes": [{"submittedAt": review}]})
    assert sync._last_activity(pr) == review
    pr["commits"] = {"nodes": [{"commit": {"committedDate": commit}}]}
    assert sync._last_activity(pr) == commit


@pytest.mark.parametrize("over", [{"state": "MERGED"}, {"isDraft": True}, {"reviewDecision": "APPROVED"}])
def test_a_pr_that_does_not_wait_for_a_review_has_no_last_word(over: dict[str, Any]) -> None:
    assert sync._last_activity(_pr(**over)) is None


def test_quiet_means_long_enough_and_nothing_to_do_for_you(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "quiet_pr_days", 14)
    waiting = {"pr_state": "OPEN", "open": [], "ci": {"state": "passed"}, "merge_state": "BLOCKED",
               "last_activity": _ago(20.5)}  # fmt: skip
    assert sync.quiet_days(waiting) == 20
    yours: list[dict[str, Any]] = [
        {"open": [{"id": "thread:1"}]},
        {"ci": {"state": "failed"}},
        {"merge_state": "DIRTY"},
    ]
    early: list[dict[str, Any]] = [{"last_activity": _ago(13.5)}, {"last_activity": None}, {"pr_state": "MERGED"}]
    for not_quiet in yours + early:
        assert sync.quiet_days({**waiting, **not_quiet}) is None, not_quiet
    assert sync.quiet_days(None) is None and sync.quiet_days({"pr_state": "OPEN"}) is None  # an older sync
    monkeypatch.setattr(get_settings(), "quiet_pr_days", 0)
    assert sync.quiet_days(waiting) is None


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`answer` is what the next query returns or raises; `asked` keeps the variables sent."""
    state: dict[str, Any] = {"answer": {}, "asked": []}

    class Client:
        async def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
            state["asked"].append(variables)
            if isinstance(state["answer"], Exception):
                raise state["answer"]
            return dict(state["answer"])

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(publish, "GitHubClient", Client)
    monkeypatch.setattr(sync, "GitHubClient", Client)
    monkeypatch.setattr(get_settings(), "github_login", "me")
    monkeypatch.setattr(get_settings(), "max_open_prs_per_repo", 3)
    return state


async def test_the_sync_query_keeps_the_last_word(github: dict[str, Any]) -> None:
    github["answer"] = {"repository": {"p5": _pr(createdAt="2026-10-01T00:00:00Z")}}
    assert await sync.pr_states("o/quiet", [5], fresh=True) == {5: "OPEN"}
    assert sync._pr_last[("o/quiet", 5)] == "2026-10-01T00:00:00Z"


async def test_many_open_prs_on_a_repo_bring_a_warning(github: dict[str, Any]) -> None:
    github["answer"] = {"search": {"issueCount": 2}}
    assert await publish.open_prs_warning("o/r") == []
    github["answer"] = {"search": {"issueCount": 4}}
    [text] = await publish.open_prs_warning("o/r")
    assert "4 open pull requests on o/r" in text
    assert github["asked"][-1]["q"] == "repo:o/r is:pr is:open author:me"


async def test_no_count_no_warning(github: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    github["answer"] = GitHubError("down")
    assert await publish.open_prs_warning("o/r") == []
    github["asked"].clear()
    monkeypatch.setattr(get_settings(), "max_open_prs_per_repo", 0)
    assert await publish.open_prs_warning("o/r") == []
    monkeypatch.setattr(get_settings(), "github_login", "")
    assert await publish.open_prs_warning("o/r") == [] and not github["asked"]
