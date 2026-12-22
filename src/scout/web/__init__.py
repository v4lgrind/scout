"""Web interface: shared template rendering helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.responses import Response

from .. import DISPLAY_NAME, REPO_URL, __version__
from ..db import kv_get
from ..i18n import current_language, has_t, t
from ..settings import Settings
from .auth import csrf_token

WEB_DIR = Path(__file__).parent
PLAYLIST_URL = "https://listenbrainz.org/playlist/"

templates = Jinja2Templates(directory=WEB_DIR / "templates")
templates.env.trim_blocks = True
templates.env.lstrip_blocks = True
templates.env.globals["t"] = t
templates.env.globals["lang"] = current_language
templates.env.globals["has_t"] = has_t
templates.env.globals["app_name"] = DISPLAY_NAME
templates.env.globals["version"] = __version__
templates.env.globals["repo_url"] = REPO_URL


def load_settings(request: Request) -> Settings:
    state = request.app.state
    return Settings.load(state.conn, state.environ)


def render(request: Request, name: str, status_code: int = 200, **context: Any) -> Response:
    context["csrf"] = csrf_token(request.session)
    context["flash"] = request.session.pop("flash", None)  # shown once
    mbid = kv_get(request.app.state.conn, "playlist_mbid")
    context["playlist_url"] = f"{PLAYLIST_URL}{mbid}" if mbid else None
    return templates.TemplateResponse(request, name, context, status_code=status_code)
