"""Tools the LLM can call to check its candidates before answering (function calling)."""

from __future__ import annotations

import json
import logging
from typing import Any

from .history import KnownSets
from .musicbrainz import MusicBrainzUnavailable
from .resolver import lookup_tracks, resolve_artist

logger = logging.getLogger(__name__)

MAX_ITEMS = 20

SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "check_artists",
            "description": (
                "Check up to 20 artist names at once: whether each exists on MusicBrainz and "
                "whether the listener already knows it. Check all your candidates in one call."
            ),
            "parameters": {
                "type": "object",
                "required": ["names"],
                "properties": {
                    "names": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_ITEMS}
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_recordings",
            "description": (
                "Check up to 20 (artist, title) pairs at once: whether each recording exists. "
                "Check all your titles in one call."
            ),
            "parameters": {
                "type": "object",
                "required": ["items"],
                "properties": {
                    "items": {
                        "type": "array",
                        "maxItems": MAX_ITEMS,
                        "items": {
                            "type": "object",
                            "required": ["artist", "title"],
                            "properties": {"artist": {"type": "string"}, "title": {"type": "string"}},
                        },
                    }
                },
            },
        },
    },
]


class ScoutTools:
    """Runs the tools against MusicBrainz, ListenBrainz and the listener's known artists."""

    schemas = SCHEMAS

    def __init__(self, mb: Any, lb: Any, known: KnownSets, excluded: Any) -> None:
        self._mb, self._lb, self._known, self._excluded = mb, lb, known, excluded
        self.calls = 0

    def run(self, name: str, arguments: str) -> str:
        """Execute one tool call; always returns a JSON string (errors included) for the model."""
        self.calls += 1
        try:
            args = json.loads(arguments or "{}")
            if name == "check_artists":
                result: Any = self.check_artists([str(n) for n in args.get("names") or []])
            elif name == "check_recordings":
                items = args.get("items") or []
                result = self.check_recordings(
                    [(str(i.get("artist", "")), str(i.get("title", ""))) for i in items if isinstance(i, dict)]
                )
            else:
                result = {"error": f"unknown tool {name}"}
        except (ValueError, AttributeError, TypeError) as exc:
            result = {"error": f"invalid arguments: {exc}"}
        logger.info("Tool %s: %s", name, json.dumps(result, ensure_ascii=False)[:300])
        return json.dumps(result, ensure_ascii=False)

    def _known_to_listener(self, mbid: str | None, name: str) -> bool:
        return self._known.contains(mbid, name) or self._excluded.has_artist(mbid, name)

    def check_artists(self, names: list[str]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for name in names[:MAX_ITEMS]:
            try:
                artist = resolve_artist(self._mb, name, "", "")
            except MusicBrainzUnavailable:
                out.append({"name": name, "error": "lookup unavailable, decide without it"})
                continue
            out.append(
                {
                    "name": name,
                    "exists": artist is not None,
                    "known_to_listener": self._known_to_listener(artist.mbid if artist else None, name),
                }
            )
        return out

    def check_recordings(self, items: list[tuple[str, str]]) -> list[dict[str, Any]] | dict[str, str]:
        items = [(a, t) for a, t in items if a.strip() and t.strip()][:MAX_ITEMS]
        failed: list[Exception] = []
        tracks = lookup_tracks(self._lb, items, failed.append)
        if failed:
            return {"error": "lookup unavailable, decide without it"}
        return [
            {"artist": a, "title": t, "exists": track is not None}
            for (a, t), track in zip(items, tracks, strict=True)
        ]
