"""Login, first-run setup wizard and settings pages."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.datastructures import FormData
from starlette.responses import Response

from .. import notify
from ..downloads_check import check_downloads, slskd_check
from ..housekeeping import load_report
from ..i18n import t
from ..listenbrainz import ListenBrainzClient
from ..llm import LLMClient, LLMError
from ..reset import reset_recommendations
from ..scheduler import reschedule
from ..settings import FIELD_BY_KEY, FIELDS, Settings, keeps_key, keeps_llm_key, save_settings
from . import load_settings, render
from .auth import (
    MIN_PASSWORD_LENGTH,
    CsrfForm,
    check_login,
    csrf_header,
    password_is_set,
    store_password,
)
from .queries import format_time

logger = logging.getLogger(__name__)

router = APIRouter()

SETUP_SECTIONS: dict[str, tuple[str, ...]] = {
    "listenbrainz": ("listenbrainz_user", "listenbrainz_token"),
    "llm": ("llm_base_url", "llm_api_key", "llm_model"),
    "jellyfin": ("jellyfin_url", "jellyfin_api_key", "jellyfin_user"),
    "slskd": ("slskd_url", "slskd_api_key"),
    "notifications": ("webhook_url", "notify_urls"),
}
# Secret URLs shown as scheme and host only, so you can see what is saved.
PREVIEWED = ("webhook_url", "notify_urls")
SETUP_REQUIRED = ("listenbrainz_user", "listenbrainz_token", "llm_base_url", "llm_model")
ACCOUNT_KEY = "auth_username"
SCHEDULE_KEYS = ("schedule_day", "schedule_time", "prefetch_time", "housekeeping_time", "timezone")
LLM_PROBE_TIMEOUT = 15.0

HttpFactory = Callable[[], httpx.Client]


@dataclass(frozen=True)
class FieldView:
    key: str
    kind: str
    secret: bool
    value: str
    locked: bool
    is_set: bool
    error: str | None
    choices: tuple[str, ...] = ()
    masked: bool = False
    preview: str = ""  # a saved secret URL with its sensitive parts hidden


def _display(settings: Settings, key: str) -> str:
    value = settings.get(key)
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def field_view(
    settings: Settings, key: str, values: dict[str, str], errors: dict[str, str]
) -> FieldView:
    field = FIELD_BY_KEY[key]
    if field.secret:
        value = ""  # secrets are never sent back to the browser
    elif key in values:
        value = values[key]
    else:
        value = _display(settings, key)
    return FieldView(
        key=key,
        kind=field.kind,
        secret=field.secret,
        value=value,
        locked=settings.is_locked(key),
        is_set=settings.has(key),
        error=errors.get(key),
        choices=field.choices,
        masked=field.secret if field.masked is None else field.masked,
        preview=(
            notify.preview_all(str(settings.get(key) or ""))
            if key in PREVIEWED and settings.has(key)
            else ""
        ),
    )


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _editable_updates(form: FormData, settings: Settings, keys: tuple[str, ...]) -> dict[str, str]:
    return {
        k: str(form[k]).strip()
        for k in keys
        if k in form and not FIELD_BY_KEY[k].env_only and not settings.is_locked(k)
    }


def _effective(settings: Settings, updates: dict[str, str], key: str) -> str:
    """The value `key` will have once `updates` is saved (mirrors save_settings)."""
    field = FIELD_BY_KEY[key]
    if key in updates and (updates[key] or not field.secret):
        return updates[key] or (field.default or "")
    return _display(settings, key)


def _token_user(http_factory: HttpFactory, token: str) -> str | None:
    with http_factory() as http:
        try:
            return ListenBrainzClient(http, token).validate_token()
        except Exception:  # any failure means the token could not be confirmed
            logger.warning("ListenBrainz token validation failed", exc_info=True)
            return None


def _slskd_problem(http_factory: HttpFactory, url: str, api_key: str) -> str | None:
    """Why slskd cannot be used with this key, or None when it can."""
    with http_factory() as http:
        _label, ok, detail = slskd_check(http, url, api_key)
    return None if ok else detail


def _models(http_factory: HttpFactory, base_url: str, api_key: str) -> list[str] | None:
    with http_factory() as http:
        try:
            client = LLMClient(http, base_url, "", api_key=api_key or None, timeout=LLM_PROBE_TIMEOUT)
            return client.list_models()
        except LLMError:
            logger.warning("Listing LLM models failed", exc_info=True)
            return None


# --- login -----------------------------------------------------------------


@router.get("/login")
def login_page(request: Request) -> Response:
    if load_settings(request).get("auth_disabled") or request.session.get("user"):
        return _redirect("/")
    return render(request, "login.html", error=None)


@router.post("/login")
def login_submit(request: Request, form: CsrfForm) -> Response:
    settings = load_settings(request)
    user = str(form.get("username", ""))
    if not check_login(request.app.state.conn, settings, user, str(form.get("password", ""))):
        return render(request, "login.html", error=t("login.error"))
    request.session.clear()
    request.session["user"] = user
    return _redirect("/")


@router.post("/logout")
def logout(request: Request, form: CsrfForm) -> Response:
    request.session.clear()
    return _redirect("/login")


# --- setup wizard ----------------------------------------------------------


def _needs_account(request: Request, settings: Settings) -> bool:
    return not settings.get("auth_disabled") and not password_is_set(request.app.state.conn, settings)


def _render_setup(
    request: Request, settings: Settings, values: dict[str, str], errors: dict[str, str]
) -> Response:
    sections = [
        (group, [field_view(settings, k, values, errors) for k in keys])
        for group, keys in SETUP_SECTIONS.items()
    ]
    account = (
        field_view(settings, ACCOUNT_KEY, values, errors) if _needs_account(request, settings) else None
    )
    return render(
        request, "setup.html",
        sections=sections, account=account, errors=errors, min_password=MIN_PASSWORD_LENGTH,
    )


@router.get("/setup")
def setup_page(request: Request) -> Response:
    return _render_setup(request, load_settings(request), {}, {})


@router.post("/setup")
def setup_submit(request: Request, form: CsrfForm) -> Response:
    state = request.app.state
    settings = load_settings(request)
    needs_account = _needs_account(request, settings)
    keys = tuple(k for keys in SETUP_SECTIONS.values() for k in keys)
    if needs_account:
        keys += (ACCOUNT_KEY,)
    updates = _editable_updates(form, settings, keys)

    def value(key: str) -> str:
        return _effective(settings, updates, key)

    errors: dict[str, str] = {}
    for key in SETUP_REQUIRED + ((ACCOUNT_KEY,) if needs_account else ()):
        if not value(key):
            errors[key] = t("setup.error.required")
    password = str(form.get("password", ""))
    if needs_account:
        if len(password) < MIN_PASSWORD_LENGTH:
            errors["password"] = t("setup.error.password_short", min=MIN_PASSWORD_LENGTH)
        elif password != str(form.get("password_confirm", "")):
            errors["password"] = t("setup.error.password_mismatch")

    lb_user, lb_token = value("listenbrainz_user"), value("listenbrainz_token")
    if lb_user and lb_token:
        name = _token_user(state.http_factory, lb_token)
        if name is None or name.casefold() != lb_user.casefold():
            errors["listenbrainz_token"] = t("setup.error.lb_token")
    llm_url = value("llm_base_url")
    llm_key = value("llm_api_key") if keeps_llm_key(settings, updates) else ""
    if llm_url and _models(state.http_factory, llm_url, llm_key) is None:
        errors["llm_base_url"] = t("setup.error.llm")
    # Checked only when edited here: an env-locked or unchanged slskd must not block the wizard.
    slskd_edited = any(k in updates and updates[k].strip() for k in ("slskd_url", "slskd_api_key"))
    slskd_key = value("slskd_api_key") if keeps_key(settings, updates, "slskd_url") else ""
    if slskd_edited and value("slskd_url"):
        if not slskd_key:
            errors["slskd_api_key"] = t("setup.error.required")
        elif problem := _slskd_problem(state.http_factory, value("slskd_url"), slskd_key):
            errors["slskd_api_key"] = problem

    if not errors:
        rejected = save_settings(state.conn, settings, updates)
        errors = {k: t(f"settings.error.{FIELD_BY_KEY[k].kind}") for k in rejected}
    if errors:
        shown = {k: v for k, v in updates.items() if not FIELD_BY_KEY[k].secret}
        return _render_setup(request, settings, shown, errors)

    if needs_account:
        store_password(state.conn, password)
        request.session.clear()  # fresh session (and CSRF token) on login
        request.session["user"] = value(ACCOUNT_KEY)
    return _redirect("/")


@router.get("/setup/models", response_class=HTMLResponse, dependencies=[Depends(csrf_header)])
def setup_models(request: Request, base_url: str = "") -> HTMLResponse:
    settings = load_settings(request)
    stored_url = _display(settings, "llm_base_url")
    url = base_url.strip() or stored_url
    # The stored key only ever goes to the stored server, never to a caller-chosen URL.
    same_server = url.rstrip("/") == stored_url.rstrip("/")
    api_key = _display(settings, "llm_api_key") if same_server else ""
    models = _models(request.app.state.http_factory, url, api_key) if url else None
    if not models:
        return HTMLResponse(f'<option value="" disabled>{escape(t("setup.error.llm"))}</option>')
    return HTMLResponse("".join(f'<option value="{escape(m)}">{escape(m)}</option>' for m in models))


# --- settings --------------------------------------------------------------


SETTINGS_TABS: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "general": (
        ("listenbrainz", ("listenbrainz_user", "listenbrainz_token")),
        ("playlist", ("playlist_title", "playlist_description", "new_tracks", "known_tracks")),
        ("schedule", ("schedule_day", "schedule_time", "timezone")),
        ("auth", ("auth_disabled", "auth_username")),
        ("interface", ("ui_language",)),
    ),
    "llm": (
        ("llm", ("llm_base_url", "llm_api_key", "llm_model", "llm_tools")),
        ("llm_advanced", ("llm_temperature", "llm_stream", "llm_extra_body")),
    ),
    "library": (
        ("jellyfin", ("jellyfin_url", "jellyfin_api_key", "jellyfin_user", "discoveries_path")),
        ("slskd", ("slskd_url", "slskd_api_key", "slskd_downloads_path")),
        ("housekeeping", ("housekeeping_mode", "housekeeping_days", "keep_destination", "housekeeping_time")),
    ),
    "notifications": (
        ("notify_webhook", ("webhook_url",)),
        ("notify_services", ("notify_urls",)),
        ("notify_when", ("notify_on_success",)),
    ),
    "maintenance": (("maintenance", ("prefetch_time", "retry_count", "retry_interval_minutes")),),
}
DEFAULT_TAB = "general"


def _tab_keys(tab: str) -> tuple[str, ...]:
    return tuple(k for _, keys in SETTINGS_TABS[tab] for k in keys)


def _render_settings(
    request: Request,
    settings: Settings,
    values: dict[str, str],
    errors: dict[str, str],
    saved: bool = False,
    tab: str = DEFAULT_TAB,
) -> Response:
    report = load_report(request.app.state.conn)
    groups = [
        (group, [field_view(settings, k, values, errors) for k in keys if not FIELD_BY_KEY[k].env_only])
        for group, keys in SETTINGS_TABS[tab]
    ]
    return render(
        request,
        "settings.html",
        tab=tab,
        tabs=list(SETTINGS_TABS),
        groups=groups,
        errors=errors,
        saved=saved,
        housekeeping_mode=settings.get("housekeeping_mode"),
        housekeeping_report=report,
        housekeeping_at=format_time(report["at"], str(settings.get("timezone"))) if report else "",
        can_wipe_files=settings.library_configured(),
    )


@router.get("/settings")
def settings_page(request: Request) -> Response:
    return _render_settings(request, load_settings(request), {}, {})


@router.get("/settings/{tab}")
def settings_tab(request: Request, tab: str) -> Response:
    if tab not in SETTINGS_TABS:
        raise HTTPException(status_code=404)
    return _render_settings(request, load_settings(request), {}, {}, tab=tab)


def _previewed_updates(
    conn: sqlite3.Connection, current: Settings, updates: dict[str, str]
) -> dict[str, str]:
    """Secret URLs are shown masked ("ntfy://•••"). Sent back unchanged they keep the saved
    value; emptied they are removed; edited around the dots they are refused."""
    errors: dict[str, str] = {}
    for key in PREVIEWED:
        if key not in updates:
            continue
        value = updates[key]
        if current.has(key) and value == notify.preview_all(str(current.get(key) or "")):
            del updates[key]
        elif not value:
            del updates[key]
            conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            conn.commit()
        elif "•" in value:
            del updates[key]
            errors[key] = t("settings.error.masked")
    return errors


def _save(request: Request, form: FormData, keys: tuple[str, ...], tab: str) -> Response:
    state = request.app.state
    before = load_settings(request)
    updates = _editable_updates(form, before, keys)
    masked_errors = _previewed_updates(state.conn, before, updates)
    rejected = save_settings(state.conn, before, updates)
    after = load_settings(request)
    errors = {k: t(f"settings.error.{FIELD_BY_KEY[k].kind}") for k in rejected}
    errors.update(masked_errors)

    if state.scheduler is not None and any(before.get(k) != after.get(k) for k in SCHEDULE_KEYS):
        try:
            reschedule(state.scheduler, after)
        except Exception:
            logger.exception("Rescheduling the weekly run failed")
            errors["schedule"] = t("settings.error.schedule")

    values = {k: updates[k] for k in rejected}
    return _render_settings(request, after, values, errors, saved=not errors, tab=tab)


@router.post("/settings")
def settings_submit(request: Request, form: CsrfForm) -> Response:
    """Save any submitted setting (all tabs post to their own URL; kept for scripts)."""
    return _save(request, form, tuple(f.key for f in FIELDS), DEFAULT_TAB)


@router.post("/settings/reset")
def settings_reset(request: Request, form: CsrfForm) -> Response:
    """Forget every recommendation (runs, suggestions, verdicts, exclusions); keep the rest.
    With ``delete_files``, also delete the downloaded files that are not favorites."""
    if form.get("confirm") != "on":
        request.session["flash"] = t("reset.unconfirmed")
        return _redirect("/settings/maintenance")
    conn = request.app.state.conn
    runner = request.app.state.runner
    delete_files = form.get("delete_files") == "on"
    if runner is None:
        result: dict[str, Any] | None = {"counts": reset_recommendations(conn), "files": None}
    else:
        result = runner.reset(delete_files)
    if result is None:
        request.session["flash"] = t("run.busy")
        return _redirect("/settings/maintenance")
    logger.info("Recommendations reset: %s", result["counts"])
    files = result["files"]
    if files is not None and files.errors:
        request.session["flash"] = t("reset.files_failed", count=len(files.errors))
    elif files is not None:
        request.session["flash"] = t("reset.done_files", count=len(files.deletes))
    else:
        request.session["flash"] = t("reset.done")
    return _redirect("/")


@router.post("/housekeeping/run")
def housekeeping_run(request: Request, form: CsrfForm) -> Response:
    runner = request.app.state.runner
    started = runner is not None and runner.start_housekeeping()
    request.session["flash"] = t("housekeeping.started" if started else "run.busy")
    return _redirect("/settings/library")


@router.post("/notifications/test")
def notifications_test(request: Request, form: CsrfForm) -> Response:
    """Send a test notification with the saved settings and report each destination."""
    results = notify.deliver(
        load_settings(request),
        notify.Notification("test", t("notify.test_title"), t("notify.test_message")),
    )
    sent = [label for label, ok in results if ok]
    failed = [label for label, ok in results if not ok]
    messages = []
    if sent:
        messages.append(t("notify.test_sent", to=", ".join(sent)))
    if failed:
        messages.append(t("notify.test_failed", to=", ".join(failed)))
    request.session["flash"] = " ".join(messages) or t("notify.test_none")
    return _redirect("/settings/notifications")


@router.post("/downloads/test")
def downloads_test(request: Request, form: CsrfForm) -> Response:
    """Check slskd, both folders and the Jellyfin library with the saved settings."""
    checks = check_downloads(load_settings(request), request.app.state.http_factory)
    request.session["flash"] = " · ".join(f"{'✔' if ok else '✖'} {label}: {detail}" for label, ok, detail in checks)
    return _redirect("/settings/library")


# Last: "/settings/reset" above must not be taken for a tab.
@router.post("/settings/{tab}")
def settings_tab_submit(request: Request, tab: str, form: CsrfForm) -> Response:
    if tab not in SETTINGS_TABS:
        raise HTTPException(status_code=404)
    return _save(request, form, _tab_keys(tab), tab)
