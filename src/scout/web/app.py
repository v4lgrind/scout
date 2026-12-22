"""FastAPI application: sessions, access rules, static files and routers."""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import Response

from ..connections import REQUIRED
from ..db import kv_get, kv_set
from ..i18n import pick_language, set_language
from ..scheduler import Runner
from ..settings import Settings
from . import WEB_DIR, routes_main, routes_setup
from .auth import password_is_set

SESSION_COOKIE = "mr_session"
OPEN_PATHS = ("/healthz",)
SETUP_PATHS = ("/setup", *(f"/setup/test/{service}" for service in REQUIRED))
LOGIN_PATHS = ("/login", "/logout")


def _secret_key(conn: sqlite3.Connection) -> str:
    key = kv_get(conn, "secret_key")
    if key is None:
        key = secrets.token_urlsafe(32)
        kv_set(conn, "secret_key", key)
    return key


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def access_redirect(request: Request) -> str | None:
    """Where a request must be sent instead of being served, or None to serve it."""
    path = request.url.path
    if path in OPEN_PATHS or path.startswith("/static/"):
        return None
    state = request.app.state
    settings = Settings.load(state.conn, state.environ)
    if not settings.get("auth_disabled"):
        if not password_is_set(state.conn, settings):
            # No account yet: only the setup wizard (which creates it) is reachable.
            return None if path in SETUP_PATHS else "/setup"
        if not request.session.get("user"):
            return None if path in LOGIN_PATHS else "/login"
    if not settings.is_configured() and path not in SETUP_PATHS + LOGIN_PATHS:
        return "/setup"
    return None


def create_app(
    conn: sqlite3.Connection,
    runner: Runner | None,
    environ: Mapping[str, str],
    scheduler: Any = None,
    http_factory: Callable[[], httpx.Client] = httpx.Client,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.conn = conn
    app.state.runner = runner
    app.state.environ = environ
    app.state.scheduler = scheduler
    app.state.http_factory = http_factory

    @app.middleware("http")
    async def access_control(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        setting = str(Settings.load(conn, environ).get("ui_language"))
        set_language(pick_language(setting, request.headers.get("accept-language")))
        target = access_redirect(request)
        if target is not None:
            return _redirect(target)
        return await call_next(request)

    # Added last so it wraps the access check: the session is loaded before it runs.
    app.add_middleware(
        SessionMiddleware,
        secret_key=_secret_key(conn),
        session_cookie=SESSION_COOKIE,
        same_site="lax",
        https_only=False,
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    app.include_router(routes_setup.router)
    app.include_router(routes_main.router)
    return app
