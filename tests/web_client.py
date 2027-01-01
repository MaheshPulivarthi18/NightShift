"""An HTTP client for the web app that has opened the link `nightshift serve` prints."""

from typing import Any

import httpx

from nightshift.web import access

BASE = "http://127.0.0.1:8000"


def signed_in(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE, cookies={access.COOKIE: access.token()}
    )
