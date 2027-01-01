"""Tests use their own database, `nightshift_test` beside the dev one (or NIGHTSHIFT_TEST_DATABASE_URL),
created and migrated when the run starts: the dev database holds real tasks, runs and spend, and tests once
deleted real run events and hit the real daily cap."""

from __future__ import annotations

import os
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

# Set in CI, where a missing database must fail the run: skipped tests would look like passing ones.
REQUIRE_DATABASE = os.environ.get("NIGHTSHIFT_REQUIRE_TEST_DATABASE", "").lower() in ("1", "true", "yes")
NO_DATABASE = "Postgres not available"
_database_up = False


def _test_database_url() -> str:
    from nightshift.config import Settings

    url = (
        os.environ.get("NIGHTSHIFT_TEST_DATABASE_URL") or Settings().database_url.rsplit("/", 1)[0] + "/nightshift_test"
    )
    if url == Settings().database_url:
        raise RuntimeError("The test database must not be the dev database.")
    return url


# before anything reads the settings (they are cached): every test, and the app under test, use this database
os.environ["NIGHTSHIFT_DATABASE_URL"] = _test_database_url()
# Fake keys, over any real ones in .env: the tests need no account, and one that is not faked cannot spend money.
os.environ["OPENROUTER_API_KEY"] = "test-openrouter-key"
os.environ["GITHUB_TOKEN"] = "test-github-token"


def pytest_sessionstart(session: pytest.Session) -> None:
    """Create the test database if needed and bring it to the latest migration. No Postgres: the tests that
    need one are skipped (see _needs_database), or the run stops when the database is required."""
    global _database_up
    import asyncio

    import psycopg
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.engine import make_url

    url = make_url(os.environ["NIGHTSHIFT_DATABASE_URL"])
    plain = url.set(drivername="postgresql")
    try:
        admin = psycopg.connect(plain.set(database="postgres").render_as_string(hide_password=False),
                                autocommit=True, connect_timeout=3)  # fmt: skip
    except psycopg.OperationalError as e:
        if REQUIRE_DATABASE:
            pytest.exit(f"{NO_DATABASE}, and NIGHTSHIFT_REQUIRE_TEST_DATABASE is set: {e}", returncode=1)
        return
    with admin:
        if not admin.execute("select 1 from pg_database where datname = %s", (url.database,)).fetchone():
            admin.execute(f'create database "{url.database}"')
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    command.upgrade(Config(os.path.join(root, "alembic.ini")), "head")

    from nightshift.health.graph import setup_checkpointer

    asyncio.run(setup_checkpointer())  # LangGraph's own tables, as `nightshift db-setup` makes them
    _database_up = True


def _needs_database() -> Generator[None, object, object]:
    """Skip a test that cannot reach Postgres, wherever it notices: in a fixture, the test or its clean-up (which
    needs the database too, and would otherwise fail over the test's own skip). Only when Postgres was already
    missing as the run started: a connection lost later is a failure, and so is a test that skips itself for want
    of a database that is there."""
    import psycopg
    from sqlalchemy.exc import OperationalError

    try:
        return (yield)
    except (OperationalError, psycopg.OperationalError):
        if _database_up:
            raise
        pytest.skip(f"{NO_DATABASE}: start it with `docker compose up -d`")
    except pytest.skip.Exception as e:
        if _database_up and str(e).startswith(NO_DATABASE):
            pytest.fail(f"Postgres is running, but the test skipped itself: {e}")
        raise


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup() -> Generator[None, object, object]:
    return (yield from _needs_database())


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call() -> Generator[None, object, object]:
    return (yield from _needs_database())


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown() -> Generator[None, object, object]:
    return (yield from _needs_database())


from fake_openrouter import models  # noqa: F401, E402  (the fixed model catalog fixture)

from nightshift import outcomes  # noqa: E402  (after the database is chosen)
from nightshift.db import Item  # noqa: E402

NOW = datetime(2026, 10, 20, tzinfo=UTC)


def make_item(number: int, kind: str = "pr", state: str = "OPEN", days_old: int = 10, **data: Any) -> Item:
    created = NOW - timedelta(days=days_old)
    item = Item(
        repo_id=1,
        number=number,
        kind=kind,
        title=f"{kind} {number}",
        body="",
        author="alice",
        state=state,
        state_reason=data.pop("state_reason", None),
        url=f"https://github.com/o/r/pull/{number}",
        labels=[],
        created_at=created,
        updated_at=data.pop("updated_at", created),
        closed_at=None,
        data={"comments": [], **data},
        content_hash=f"h{number}",
    )
    return item


@pytest.fixture
def now() -> datetime:
    return NOW


@pytest.fixture(autouse=True)
def no_learning(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Tests never write model outcomes to the shared dev database, where they would steer the real
    router. A test that checks outcomes themselves is marked real_outcomes and cleans up after itself."""
    if "real_outcomes" in request.keywords:
        return

    async def record(*_: Any, **__: Any) -> None:
        return None

    async def stats(_: str) -> dict[str, outcomes.ModelStats]:
        return {}

    monkeypatch.setattr(outcomes, "record", record)
    monkeypatch.setattr(outcomes, "stats", stats)


@pytest.fixture(autouse=True)
def reports_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """Task folders and reports a test writes go to its own temporary folder, never the real reports/."""
    from nightshift.config import get_settings

    monkeypatch.setattr(get_settings(), "reports_dir", str(tmp_path / "reports"))


@pytest.fixture(autouse=True)
def no_onboarding(monkeypatch: pytest.MonkeyPatch) -> None:
    """Adding a repo through the API starts its setup in a real sandbox; tests that add repos must not."""
    from nightshift.web import api

    monkeypatch.setattr(api, "_start_onboard", lambda repo, run_id: None)


@pytest.fixture(autouse=True)
async def no_stray_run_events() -> Any:
    """Run events a test wrote for runs it has since deleted stay behind (they do not cascade). Remove those,
    and only those: events of real runs, even ones running while the tests run, keep their run row."""
    from sqlalchemy import delete, func, select

    from nightshift.db import Run, RunEvent, session_scope

    try:
        async with session_scope() as s:
            start = (await s.execute(select(func.coalesce(func.max(RunEvent.id), 0)))).scalar_one()
    except Exception:  # no database: nothing to clean
        yield
        return
    yield
    async with session_scope() as s:
        await s.execute(delete(RunEvent).where(RunEvent.id > start, RunEvent.run_id.not_in(select(Run.run_id))))


@pytest.fixture(autouse=True)
def budgets_for_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Spend caps are checked against the real ledger, so a busy day of real work (benchmarks) would refuse the
    tests' fake model calls. Tests get room; a test about budgets sets its own caps, which win."""
    from nightshift.config import get_settings

    monkeypatch.setattr(get_settings(), "daily_budget_usd", 1_000_000.0)
    monkeypatch.setattr(get_settings(), "monthly_budget_usd", 1_000_000.0)


@pytest.fixture(autouse=True)
def no_worktrees(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, tmp_path: Any) -> None:
    """Runs write their change into a worktree cloned from GitHub; tests must not reach the network or the real
    ~/.nightshift. A test about worktrees is marked real_worktrees and sets up its own origin."""
    from nightshift.config import get_settings
    from nightshift.worker import worktree

    monkeypatch.setattr(get_settings(), "worktrees_dir", str(tmp_path / "nightshift"))
    if "real_worktrees" in request.keywords:
        return

    async def off(*_: Any, **__: Any) -> Any:
        raise worktree.WorktreeError("worktrees are off in tests")

    monkeypatch.setattr(worktree, "ensure", off)
