"""Check one service with the address and key given: used by "Test connection" and the wizard."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from scout.downloads_check import slskd_check
from scout.i18n import t
from scout.library import JellyfinLibrary, JellyfinUserNotFound, LibraryUnavailable
from scout.listenbrainz import ListenBrainzClient, ListenBrainzError
from scout.llm import LLMClient, LLMError

logger = logging.getLogger(__name__)

LLM_PROBE_TIMEOUT = 15.0
# What each service needs before it can be called (the LLM key is optional: local servers have none).
REQUIRED = {
    "listenbrainz": ("listenbrainz_user", "listenbrainz_token"),
    "llm": ("llm_base_url",),
    "jellyfin": ("jellyfin_url", "jellyfin_api_key", "jellyfin_user"),
    "slskd": ("slskd_url", "slskd_api_key"),
}
SECRET = {
    "listenbrainz": "listenbrainz_token",
    "llm": "llm_api_key",
    "jellyfin": "jellyfin_api_key",
    "slskd": "slskd_api_key",
}

Value = Callable[[str], str]


@dataclass(frozen=True)
class Connection:
    ok: bool
    message: str
    field: str = ""  # the setting to correct when it failed
    models: tuple[str, ...] = ()


def check_connection(service: str, http_factory: Callable[[], httpx.Client], value: Value) -> Connection:
    """Call ``service`` with the settings ``value(key)`` returns. Saves nothing, never raises."""
    missing = [k for k in REQUIRED[service] if not value(k)]
    if missing:
        fields = ", ".join(t(f"field.{k}") for k in missing)
        return Connection(False, t("connection.missing", fields=fields), missing[0])
    if not value(SECRET[service]).isascii():  # typically the dots of a masked key: no header can hold them
        return Connection(False, t("connection.odd_key"), SECRET[service])
    with http_factory() as http:
        try:
            return _CHECKS[service](http, value)
        except httpx.InvalidURL:
            return Connection(False, t("connection.unreachable"), REQUIRED[service][0])


def _failure(exc: Exception, url_field: str, key_field: str, not_api: str) -> Connection:
    """What to correct, from the error under a client's exception."""
    logger.info("Connection test failed: %s", exc)
    cause = exc.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        status = cause.response.status_code
        if status in (401, 403):
            return Connection(False, t("connection.bad_key"), key_field)
        if status != 404 and status >= 400:
            return Connection(False, t("connection.http_error", status=status), url_field)
        return Connection(False, not_api, url_field)
    if isinstance(cause, httpx.HTTPError | httpx.InvalidURL):
        return Connection(False, t("connection.unreachable"), url_field)
    return Connection(False, not_api, url_field)


def _listenbrainz(http: httpx.Client, value: Value) -> Connection:
    try:
        name = ListenBrainzClient(http, value("listenbrainz_token")).validate_token()
    except ListenBrainzError as exc:
        logger.info("Connection test failed: %s", exc)
        return Connection(False, t("connection.lb_unreachable"), "listenbrainz_token")
    if name is None:
        return Connection(False, t("connection.bad_key"), "listenbrainz_token")
    if name.casefold() != value("listenbrainz_user").casefold():
        return Connection(False, t("connection.lb_other_user"), "listenbrainz_token")
    return Connection(True, t("connection.ok"))


def _llm(http: httpx.Client, value: Value) -> Connection:
    url, key, model = value("llm_base_url"), value("llm_api_key"), value("llm_model")
    try:
        models = _models(http, url, key)
    except LLMError as exc:
        failed = _failure(exc, "llm_base_url", "llm_api_key", t("connection.not_llm"))
        if failed.field == "llm_api_key" and not key:
            return Connection(False, t("connection.key_needed"), "llm_api_key")
        return failed
    messages = [t("connection.llm_ok", count=len(models))]
    if key and _lists_models_to_anyone(http, url):
        status = _key_status(http, url, key)
        if status in (401, 403):
            return Connection(False, t("connection.bad_key"), "llm_api_key", tuple(models))
        if status != 200:
            messages.append(t("connection.key_unchecked"))
    if model and model not in models:
        messages.append(t("connection.model_unknown", model=model))
    return Connection(True, " ".join(messages), models=tuple(models))


def _models(http: httpx.Client, url: str, key: str) -> list[str]:
    return LLMClient(http, url, "", api_key=key or None, timeout=LLM_PROBE_TIMEOUT).list_models()


def _lists_models_to_anyone(http: httpx.Client, url: str) -> bool:
    """OpenRouter does, even with a wrong key: listing models then says nothing about the key."""
    try:
        _models(http, url, "")
    except LLMError:
        return False
    return True


def _key_status(http: httpx.Client, url: str, key: str) -> int | None:
    """Status of OpenRouter's "current key" endpoint (other servers answer 404)."""
    try:
        headers = {"Authorization": f"Bearer {key}"}
        return http.get(f"{url.rstrip('/')}/key", headers=headers, timeout=LLM_PROBE_TIMEOUT).status_code
    except httpx.HTTPError:
        return None


def _jellyfin(http: httpx.Client, value: Value) -> Connection:
    library = JellyfinLibrary(http, value("jellyfin_url"), value("jellyfin_api_key"), value("jellyfin_user"), "")
    try:
        library.check_user()
    except JellyfinUserNotFound:
        return Connection(False, t("connection.jellyfin_user"), "jellyfin_user")
    except LibraryUnavailable as exc:
        return _failure(exc, "jellyfin_url", "jellyfin_api_key", t("connection.not_jellyfin"))
    return Connection(True, t("connection.ok"))


def _slskd(http: httpx.Client, value: Value) -> Connection:
    _label, ok, detail = slskd_check(http, value("slskd_url"), value("slskd_api_key"))
    return Connection(True, t("connection.ok")) if ok else Connection(False, detail, "slskd_api_key")


_CHECKS: dict[str, Callable[[httpx.Client, Value], Connection]] = {
    "listenbrainz": _listenbrainz,
    "llm": _llm,
    "jellyfin": _jellyfin,
    "slskd": _slskd,
}
