"""`nightshift setup`: keys are tried before they are saved, a failed step stops the install, and `--check` changes
nothing. The tools, GitHub and OpenRouter are faked."""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import httpx
import pytest
import respx

from nightshift import setup

GOOD = "sk-or-good"


@pytest.fixture
def clone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A clone with every tool there, and both services answering for the good keys only."""
    (tmp_path / "docker-compose.yml").touch()
    (tmp_path / ".env.example").write_text("# keep me\nOPENROUTER_API_KEY=\nGITHUB_TOKEN=\nNIGHTSHIFT_GITHUB_LOGIN=\n")
    monkeypatch.setattr(setup, "ROOT", tmp_path)
    monkeypatch.setattr(setup, "tool_problems", lambda: ([], []))
    for name in (setup.OPENROUTER_KEY, setup.GITHUB_TOKEN, setup.LOGIN):
        monkeypatch.setenv(name, "")  # so that what the setup puts there is undone after the test
        monkeypatch.delenv(name)

    def openrouter(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if request.headers["Authorization"] == f"Bearer {GOOD}" else 401, json={})

    def github(request: httpx.Request) -> httpx.Response:
        token = request.headers["Authorization"].removeprefix("Bearer ")
        scopes = {"classic-write": "repo, read:org", "classic-read": "read:org"}.get(token)
        known = scopes is not None or token == "fine"
        return httpx.Response(
            200 if known else 401, json={"login": "me"}, headers={"x-oauth-scopes": scopes} if scopes else {}
        )

    respx.get("https://openrouter.ai/api/v1/key").mock(side_effect=openrouter)
    respx.get("https://api.github.com/user").mock(side_effect=github)
    return tmp_path


def _answers(monkeypatch: pytest.MonkeyPatch, *answers: str) -> None:
    left = list(answers)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(setup.typer, "prompt", lambda *_, **__: left.pop(0))


@respx.mock
def test_a_fresh_install_asks_for_the_keys_and_keeps_only_good_ones(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(setup, "run_step", lambda what, *_: ran.append(what) or True)
    _answers(monkeypatch, "sk-or-wrong", GOOD, "classic-write", "fine")
    assert setup.run() == 0
    env = (clone / ".env").read_text()
    assert env == f"# keep me\nOPENROUTER_API_KEY={GOOD}\nGITHUB_TOKEN=fine\nNIGHTSHIFT_GITHUB_LOGIN=me\n"
    assert stat.S_IMODE((clone / ".env").stat().st_mode) == 0o600
    assert len(ran) == len(setup.STEPS)
    out = capsys.readouterr().out
    assert "can do more than read (repo)" in out and "nightshift serve" in out
    assert GOOD not in out and "sk-or-wrong" not in out  # a key is never printed


@respx.mock
def test_missing_keys_do_not_stop_the_install(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ran: list[str] = []
    monkeypatch.setattr(setup, "run_step", lambda what, *_: ran.append(what) or True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert setup.run() == 1 and len(ran) == len(setup.STEPS)
    out = capsys.readouterr().out
    assert "OPENROUTER_API_KEY in .env is missing" in out and "GITHUB_TOKEN in .env is missing" in out


@respx.mock
def test_check_changes_nothing_and_names_an_expired_key(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(setup, "run_step", lambda *_: pytest.fail("nothing may run"))
    before = f"OPENROUTER_API_KEY={GOOD}\nGITHUB_TOKEN=expired\nNIGHTSHIFT_GITHUB_LOGIN=me\n"
    (clone / ".env").write_text(before)
    assert setup.run(check=True) == 1
    assert "GITHUB_TOKEN in .env is refused by GitHub (401)" in capsys.readouterr().out
    assert (clone / ".env").read_text() == before and sorted(p.name for p in clone.iterdir()) == [
        ".env", ".env.example", "docker-compose.yml"]  # fmt: skip


@respx.mock
def test_a_failed_step_stops_and_shows_why(
    clone: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    say = [sys.executable, "-c"]
    monkeypatch.setattr(setup, "STEPS", [
        ("One", ".", [*say, "print('fine')"]),
        ("Two", ".", [*say, "print('port is taken'); raise SystemExit(3)"]),
        ("Three", ".", [*say, "open('three', 'w')"]),
    ])  # fmt: skip
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert setup.run() == 1
    out = capsys.readouterr().out
    assert "port is taken" in out and "fine" not in out and "again" in out
    assert not (clone / "three").exists() and "fine" in (clone / "setup.log").read_text()


def test_missing_tools_stop_before_anything_is_written(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup, "tool_problems", lambda: (["Docker is installed but not running: start it"], []))
    assert setup.run() == 1 and not (clone / ".env").exists()


def test_a_key_cannot_add_lines_to_the_settings(clone: Path) -> None:
    env = clone / ".env"
    env.write_text("GITHUB_TOKEN=a\nOTHER=1\n")
    with pytest.raises(ValueError, match="characters"):
        setup.save_value(env, "GITHUB_TOKEN", "a\nNIGHTSHIFT_DAILY_BUDGET_USD=999")
    assert env.read_text() == "GITHUB_TOKEN=a\nOTHER=1\n"
