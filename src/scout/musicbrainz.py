import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from .mbcache import MBCache

# MusicBrainz often answers 503 "busy" for minutes at a time; a weekly batch can wait (~5 min max).
_BACKOFF = (2, 4, 8, 16, 30, 30, 30, 60, 60, 60)
_LUCENE_SPECIAL = re.compile(r'(&&|\|\||[+\-!(){}\[\]^"~*?:\\/])')


class MusicBrainzUnavailable(Exception):
    pass


@dataclass(frozen=True)
class ArtistCandidate:
    mbid: str
    name: str
    score: int
    country: str | None
    begin_year: int | None
    end_year: int | None
    aliases: tuple[str, ...]


@dataclass(frozen=True)
class RecordingCandidate:
    mbid: str
    title: str
    score: int
    artist_mbids: tuple[str, ...]
    release_titles: tuple[str, ...]


def lucene_escape(s: str) -> str:
    return _LUCENE_SPECIAL.sub(r"\\\1", s)


def _year(date: str | None) -> int | None:
    try:
        return int((date or "")[:4])
    except ValueError:
        return None


def _parse_artist(raw: dict[str, Any]) -> ArtistCandidate:
    span = raw.get("life-span") or {}
    return ArtistCandidate(
        mbid=raw["id"],
        name=raw.get("name", ""),
        score=int(raw.get("score", 0)),
        country=raw.get("country"),
        begin_year=_year(span.get("begin")),
        end_year=_year(span.get("end")),
        aliases=tuple(a["name"] for a in raw.get("aliases") or [] if a.get("name")),
    )


def _parse_recording(raw: dict[str, Any]) -> RecordingCandidate:
    return RecordingCandidate(
        mbid=raw["id"],
        title=raw.get("title", ""),
        score=int(raw.get("score", 100)),
        artist_mbids=tuple(
            c["artist"]["id"] for c in raw.get("artist-credit") or [] if c.get("artist")
        ),
        release_titles=tuple(r["title"] for r in raw.get("releases") or [] if r.get("title")),
    )


class MusicBrainzClient:
    def __init__(
        self,
        http: httpx.Client,
        user_agent: str,
        min_interval: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        base_url: str = "https://musicbrainz.org/ws/2",
        cache: MBCache | None = None,
    ) -> None:
        self._cache = cache
        self._http = http
        self._ua = user_agent
        self._min_interval = min_interval
        self._clock = clock
        self._sleep = sleep
        self._base = base_url.rstrip("/")
        self._lock = threading.Lock()
        self._last_start: float | None = None

    def _wait_turn(self) -> None:
        with self._lock:
            if self._last_start is not None:
                wait = self._min_interval - (self._clock() - self._last_start)
                if wait > 0:
                    self._sleep(wait)
            self._last_start = self._clock()

    def _request(self, path: str, params: dict[str, Any]) -> Any:
        if self._cache is None:
            return self._fetch(path, params)
        key = path + "?" + urlencode(sorted(params.items()))
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        data = self._fetch(path, params)
        self._cache.put(key, data)
        return data

    def _fetch(self, path: str, params: dict[str, Any]) -> Any:
        attempt = 0
        while True:
            self._wait_turn()
            try:
                resp = self._http.get(
                    self._base + path,
                    params={**params, "fmt": "json"},
                    headers={"User-Agent": self._ua},
                )
            except httpx.TransportError as exc:
                failure = f"transport error: {exc}"
            else:
                status = resp.status_code
                if status < 300:
                    return resp.json()
                if status != 503:
                    raise MusicBrainzUnavailable(
                        f"MusicBrainz GET {path} failed: {status} {resp.text[:200]}"
                    )
                failure = "server busy (503)"
            if attempt >= len(_BACKOFF):
                raise MusicBrainzUnavailable(
                    f"MusicBrainz unavailable after {attempt} retries: {failure}"
                )
            self._sleep(_BACKOFF[attempt])
            attempt += 1

    def search_artists(self, name: str, limit: int = 10) -> list[ArtistCandidate]:
        data = self._request(
            "/artist", {"query": f'artist:"{lucene_escape(name)}"', "limit": limit}
        )
        return [_parse_artist(a) for a in data.get("artists", [])]

    def search_recordings(
        self, artist_mbid: str, title: str, limit: int = 10
    ) -> list[RecordingCandidate]:
        query = f'recording:"{lucene_escape(title)}" AND arid:{artist_mbid}'
        data = self._request("/recording", {"query": query, "limit": limit})
        return [_parse_recording(r) for r in data.get("recordings", [])]

    def browse_recordings(
        self, artist_mbid: str, limit: int = 100
    ) -> list[RecordingCandidate]:
        data = self._request(
            "/recording", {"artist": artist_mbid, "limit": limit, "inc": "artist-credits"}
        )
        return [_parse_recording(r) for r in data.get("recordings", [])]
