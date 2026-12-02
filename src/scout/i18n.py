"""User-visible strings, loaded from locales/<lang>.json; the language is chosen per request."""

from __future__ import annotations

import json
from contextvars import ContextVar
from functools import cache
from importlib.resources import files

LANGUAGES = ("en", "fr")
DEFAULT = "en"
_current: ContextVar[str] = ContextVar("ui_language", default=DEFAULT)


@cache
def _strings(lang: str) -> dict[str, str]:
    text = files("scout").joinpath(f"locales/{lang}.json").read_text(encoding="utf-8")
    return json.loads(text)


def pick_language(setting: str, accept_language: str | None) -> str:
    """The UI language: the setting, or with "auto" the browser's first supported language."""
    if setting in LANGUAGES:
        return setting
    for part in (accept_language or "").split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in LANGUAGES:
            return code
    return DEFAULT


def set_language(lang: str) -> None:
    _current.set(lang if lang in LANGUAGES else DEFAULT)


def current_language() -> str:
    return _current.get()


def has_t(key: str) -> bool:
    return key in _strings(DEFAULT)


def t(key: str, **kw: object) -> str:
    """Translate `key` in the current language (English as fallback); a missing key renders
    as itself so it is easy to spot."""
    text = _strings(_current.get()).get(key) or _strings(DEFAULT).get(key, key)
    return text.format(**kw) if kw else text
