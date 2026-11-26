"""Web interface: shared template rendering helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates
from starlette.responses import Response

from .. import APP_NAME
from ..i18n import t
from ..settings import Settings
from .auth import csrf_token

WEB_DIR = Path(__file__).parent

templates = Jinja2Templates(directory=WEB_DIR / "templates")
templates.env.trim_blocks = True
templates.env.lstrip_blocks = True
templates.env.globals["t"] = t
templates.env.globals["app_name"] = APP_NAME


def load_settings(request: Request) -> Settings:
    state = request.app.state
    return Settings.load(state.conn, state.environ)


def render(request: Request, name: str, status_code: int = 200, **context: Any) -> Response:
    context["csrf"] = csrf_token(request.session)
    return templates.TemplateResponse(request, name, context, status_code=status_code)
