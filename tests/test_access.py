"""Only a browser that opened the printed link may use the web app, and only under the app's own name."""

from __future__ import annotations

import stat
from pathlib import Path

import httpx
import pytest
from web_client import BASE, signed_in

from nightshift.config import get_settings
from nightshift.web import access
from nightshift.web.app import app


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(get_settings(), "worktrees_dir", str(tmp_path))
    return tmp_path


def stranger(base: str = BASE) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base)


async def test_every_api_route_refuses_a_caller_without_the_secret() -> None:
    """What code in a sandbox, or any other program on the machine, would send: JSON and no browser headers."""
    paths = app.openapi()["paths"]
    assert len(paths) > 50
    async with stranger() as c:
        for path, methods in paths.items():
            if path in access.OPEN:
                continue
            for method in methods:
                res = await c.request(method, path.replace("{", "").replace("}", ""), json={"confirm": True})
                assert res.status_code == 401, (method, path)
        assert (await c.get("/")).status_code == 401
        assert (await c.get("/api/version", headers={"cookie": f"{access.COOKIE}=guess"})).status_code == 401


async def test_the_link_signs_a_browser_in() -> None:
    link = access.login_link("127.0.0.1", 8000)
    async with stranger() as c:
        assert (await c.get("/api/login?token=guess")).status_code == 401
        res = await c.get(link)
        assert (res.status_code, res.headers["location"]) == (303, "/")
        cookie = res.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=lax" in cookie
        assert (await c.get("/api/version")).status_code == 200


async def test_another_name_for_this_machine_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS rebinding: evil.test resolves to 127.0.0.1, so the browser treats its page as the same origin."""
    async with signed_in(app) as c:
        evil = {"host": "evil.test:8000", "origin": "http://evil.test:8000", "sec-fetch-site": "same-origin"}
        assert (await c.post("/api/control/kill", json={"killed": True}, headers=evil)).status_code == 403
        for host in ("", "127.0.0.1.evil.test", "localhost.evil.test:8000", "host.docker.internal:8000"):
            assert (await c.get("/api/version", headers={"host": host})).status_code == 403, host
        for host in ("localhost:5173", "LOCALHOST", "127.0.0.1"):
            assert (await c.get("/api/version", headers={"host": host})).status_code == 200, host
        monkeypatch.setattr(get_settings(), "allowed_hosts", ["nightshift.lan"])
        assert (await c.get("/api/version", headers={"host": "nightshift.lan:8000"})).status_code == 200


def test_the_secret_is_kept_and_private(home: Path) -> None:
    first = access.token()
    assert len(first) > 40 and access.token() == first
    file = home / "web-token"
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    file.write_text("")
    assert access.token() not in ("", first)
