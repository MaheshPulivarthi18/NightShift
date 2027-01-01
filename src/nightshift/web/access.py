"""Who may use the web app: a browser that opened the link `nightshift serve` prints.

The app can publish with the operator's `gh` login, and binding to 127.0.0.1 alone does not keep others out:
any program on the machine can connect, and a website can point its own name at 127.0.0.1 (DNS rebinding). So
  - the Host header must be a name this app is served under, and
  - every API call carries a secret, kept in a file only the operator can read. The printed link
    (/api/login?token=...) trades it for an HttpOnly cookie, so the link is needed once per browser.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from nightshift.config import get_settings

COOKIE = "nightshift_access"
COOKIE_SECONDS = 400 * 24 * 3600  # the longest browsers keep one
LOGIN = "/api/login"
OPEN = (LOGIN, "/health")  # answer without the secret; so do the built app's own files under /assets
LOCAL_HOSTS = ("127.0.0.1", "localhost")
SIGN_IN = "Open the link that `nightshift serve` prints to sign this browser in (`nightshift link` shows it again)."

router = APIRouter()


def token() -> str:
    """This machine's secret, made on first use. Delete the file to sign every browser out."""
    path = Path(get_settings().worktrees_dir).expanduser() / "web-token"
    for _ in range(2):
        try:
            if saved := path.read_text().strip():
                return saved
            path.unlink()  # empty: a write that was cut off
        except FileNotFoundError:
            pass
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:  # another process made it just now
            continue
        with os.fdopen(fd, "w") as f:
            f.write(made := secrets.token_urlsafe(32))
        return made
    raise RuntimeError(f"Cannot read or write {path}")


def login_link(host: str, port: int) -> str:
    shown = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    return f"http://{shown}:{port}{LOGIN}?token={token()}"


def _same(given: str | None) -> bool:
    return bool(given) and secrets.compare_digest((given or "").encode(), token().encode())


def host_allowed(header: str) -> bool:
    name = header.rsplit(":", 1)[0] if header.rsplit(":", 1)[-1].isdigit() else header
    return name.lower() in {*LOCAL_HOSTS, *(h.lower() for h in get_settings().allowed_hosts)}


@router.get(LOGIN)
async def login(token: str = "") -> RedirectResponse:
    if not _same(token):
        raise HTTPException(401, f"That link is not valid here. {SIGN_IN}")
    res = RedirectResponse("/", status_code=303)
    res.set_cookie(COOKIE, token, max_age=COOKIE_SECONDS, httponly=True, samesite="lax")
    return res


class Access:
    """Middleware in front of everything, so a route added later is covered without having to remember it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":  # the app has no websockets; one added later must decide its own access
            raise RuntimeError(f"{scope['type']} connections are not supported")
        request = Request(scope)
        path = scope["path"]
        if not host_allowed(request.headers.get("host", "")):
            detail = "NightShift is not served under this name. Add it to NIGHTSHIFT_ALLOWED_HOSTS if it should be."
            return await JSONResponse({"detail": detail}, status_code=403)(scope, receive, send)
        if path in OPEN or path.startswith("/assets/") or _same(request.cookies.get(COOKIE)):
            return await self.app(scope, receive, send)
        if path.startswith("/api/"):
            return await JSONResponse({"detail": SIGN_IN}, status_code=401)(scope, receive, send)
        page = f"<!doctype html><title>NightShift</title><p style='font:16px system-ui;margin:3rem'>{SIGN_IN}</p>"
        return await HTMLResponse(page, status_code=401)(scope, receive, send)
