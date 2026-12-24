"""Keep other web sites away from the local API.

The API has no login: it can read database metadata, open local DuckDB files and call a
model server, so only this app's own page may drive it.

- Host check: a site that points its own domain name at 127.0.0.1 (DNS rebinding) sends
  that name in the Host header, so only local names are accepted.
- Origin check: a browser sends Origin on cross-site requests, including file uploads that
  need no CORS preflight. A request that changes or reads anything by POST must come from
  this server's own page (or the Vite dev server).

`DWW_ALLOWED_HOSTS` (comma separated, or *) adds host names; `dw-wizard --host` sets it
when you choose to listen on a network address.
"""
from __future__ import annotations

import os
from urllib.parse import urlsplit

from starlette.responses import JSONResponse

LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
DEV_ORIGIN = "http://localhost:5173"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _hostname(netloc: str) -> str:
    try:
        return (urlsplit("//" + netloc).hostname or "").lower()
    except ValueError:
        return ""


def refusal(method: str, host: str, origin: str | None) -> str | None:
    """Why a request is refused, or None when it may go ahead."""
    extra = {h.strip().lower() for h in os.getenv("DWW_ALLOWED_HOSTS", "").split(",")
             if h.strip()}
    if "*" not in extra and _hostname(host) not in LOCAL_HOSTS | extra:
        return "Host not allowed"
    if method not in SAFE_METHODS and origin is not None and origin != DEV_ORIGIN:
        if urlsplit(origin).netloc.lower() != host.lower():
            return "Cross-site request refused"
    return None


class LocalOnly:
    """ASGI middleware around the whole app, static files included."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k: v.decode("latin-1") for k, v in scope["headers"]}
            why = refusal(scope["method"], headers.get(b"host", ""), headers.get(b"origin"))
            if why:
                await JSONResponse({"detail": why}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)
