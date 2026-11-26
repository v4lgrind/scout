"""User-visible strings, loaded from locales/en.json (English only in v1)."""

from __future__ import annotations

import json
from functools import cache
from importlib.resources import files

LOCALE = "en"


@cache
def _strings() -> dict[str, str]:
    text = files("music_recommander").joinpath(f"locales/{LOCALE}.json").read_text(encoding="utf-8")
    return json.loads(text)


def t(key: str, **kw: object) -> str:
    """Translate `key`; a missing key renders as itself so it is easy to spot."""
    text = _strings().get(key, key)
    return text.format(**kw) if kw else text
