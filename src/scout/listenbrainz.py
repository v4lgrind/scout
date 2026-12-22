import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from scout.models import Listen

_JSPF_EXT = "https://musicbrainz.org/doc/jspf#playlist"
_RECORDING_URL = "https://musicbrainz.org/recording/"
_BACKOFF = (2, 4, 8)
_MAX_RATE_SLEEP = 60
MAX_LOOKUPS_PER_POST = 50
_LOOKUP_KEYS = ("recordings", "payload", "results", "data")

logger = logging.getLogger(__name__)


class ListenBrainzError(Exception):
    pass


class ListenBrainzUnavailable(ListenBrainzError):
    pass


@dataclass(frozen=True)
class PopularRecording:
    recording_mbid: str
    title: str
    listen_count: int


COVER_ART = "https://coverartarchive.org"


@dataclass(frozen=True)
class RecordingInfo:
    length_s: int | None
    album: str | None
    album_artist: str | None = None
    year: int | None = None
    release_mbid: str | None = None
    release_group_mbid: str | None = None
    cover_url: str | None = None


@dataclass(frozen=True)
class LookupMatch:
    artist_mbids: tuple[str, ...]
    artist_credit_name: str
    recording_mbid: str
    recording_name: str


def _lookup_entries(data: Any) -> list[Any]:
    """The lookup answer is a list; also accept one wrapped in a dict, just in case."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in _LOOKUP_KEYS:
            if isinstance(data.get(key), list):
                return data[key]
        for value in data.values():
            if isinstance(value, list):
                return value
    return []


def _parse_match(raw: Any) -> LookupMatch | None:
    if not isinstance(raw, dict):
        return None
    recording = raw.get("recording_mbid")
    raw_mbids = raw.get("artist_mbids")
    mbids = tuple(m for m in raw_mbids if isinstance(m, str) and m) if isinstance(raw_mbids, list) else ()
    if not isinstance(recording, str) or not recording or not mbids:
        return None
    return LookupMatch(
        artist_mbids=mbids,
        artist_credit_name=str(raw.get("artist_credit_name") or ""),
        recording_mbid=recording,
        recording_name=str(raw.get("recording_name") or ""),
    )


def _tracks(recording_mbids: list[str]) -> list[dict[str, str]]:
    return [{"identifier": _RECORDING_URL + m} for m in recording_mbids]


def _parse_listen(raw: dict[str, Any]) -> Listen:
    meta = raw.get("track_metadata") or {}
    mapping = meta.get("mbid_mapping") or {}
    info = meta.get("additional_info") or {}
    artist_name = meta.get("artist_name", "")
    recording_mbid = mapping.get("recording_mbid") or info.get("recording_mbid")
    if mapping.get("artists"):
        artists = tuple(
            (a.get("artist_mbid"), a.get("artist_credit_name", ""))
            for a in mapping["artists"]
        )
    else:
        mbids = info.get("artist_mbids") or []
        only = mbids[0] if len(mbids) == 1 else None
        artists = ((only, artist_name),)
    return Listen(
        listened_at=raw["listened_at"],
        artist_credit=artist_name,
        track_name=meta.get("track_name", ""),
        recording_mbid=recording_mbid,
        artists=artists,
    )


class ListenBrainzClient:
    def __init__(
        self,
        http: httpx.Client,
        token: str | None,
        base_url: str = "https://api.listenbrainz.org",
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http
        self._token = token
        self._base = base_url.rstrip("/")
        self._sleep = sleep

    def _auth(self) -> dict[str, str]:
        if not self._token:
            raise ListenBrainzError("ListenBrainz token not configured")
        return {"Authorization": f"Token {self._token}"}

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        auth: bool = False,
        allow_404: bool = False,
    ) -> httpx.Response | None:
        headers = self._auth() if auth else {}
        attempt = 0
        while True:
            try:
                resp = self._http.request(
                    method, self._base + path, params=params, json=json, headers=headers
                )
            except httpx.TransportError as exc:
                failure = f"transport error: {exc}"
                delay: float = _BACKOFF[attempt] if attempt < len(_BACKOFF) else 0
            else:
                status = resp.status_code
                if status < 400:
                    return resp
                if status == 404 and allow_404:
                    return None
                if status == 429:
                    failure = "rate limited (429)"
                    try:
                        reset = float(resp.headers.get("X-RateLimit-Reset-In", "1"))
                    except ValueError:
                        reset = 1
                    delay = min(reset, _MAX_RATE_SLEEP)
                elif status >= 500:
                    failure = f"server error ({status})"
                    delay = _BACKOFF[attempt] if attempt < len(_BACKOFF) else 0
                else:
                    raise ListenBrainzError(
                        f"ListenBrainz {method} {path} failed: {status} {resp.text[:200]}"
                    )
            if attempt >= len(_BACKOFF):
                raise ListenBrainzUnavailable(
                    f"ListenBrainz unavailable after {attempt} retries: {failure}"
                )
            self._sleep(delay)
            attempt += 1

    def _json(self, *args: Any, **kwargs: Any) -> Any:
        resp = self._request(*args, **kwargs)
        assert resp is not None
        return resp.json()

    def get_listens(
        self, user: str, max_ts: int | None = None, count: int = 1000
    ) -> list[Listen]:
        params: dict[str, Any] = {"count": count}
        if max_ts is not None:
            params["max_ts"] = max_ts
        data = self._json("GET", f"/1/user/{user}/listens", params=params)
        return [_parse_listen(r) for r in data["payload"]["listens"]]

    def top_recordings_for_artist(self, artist_mbid: str) -> list[PopularRecording]:
        data = self._json("GET", f"/1/popularity/top-recordings-for-artist/{artist_mbid}")
        return [
            PopularRecording(
                recording_mbid=r["recording_mbid"],
                title=r.get("recording_name", ""),
                listen_count=r.get("total_listen_count", 0),
            )
            for r in data
        ]

    def lookup_recordings(self, items: list[tuple[str, str]]) -> list[LookupMatch | None]:
        """Map (artist, title) pairs to MBIDs, same order as `items`; None where nothing matched.

        The lookup is fuzzy: callers must check the returned names themselves.
        """
        self._auth()
        out: list[LookupMatch | None] = []
        for start in range(0, len(items), MAX_LOOKUPS_PER_POST):
            chunk = items[start : start + MAX_LOOKUPS_PER_POST]
            body = {"recordings": [{"artist_name": a, "recording_name": t} for a, t in chunk]}
            entries = _lookup_entries(self._json("POST", "/1/metadata/lookup/", json=body, auth=True))
            if len(entries) != len(chunk):
                logger.warning(
                    "ListenBrainz lookup returned %d entries for %d items", len(entries), len(chunk)
                )
            out += [_parse_match(entries[i]) if i < len(entries) else None for i in range(len(chunk))]
        return out

    def recording_info(self, recording_mbids: list[str]) -> dict[str, RecordingInfo]:
        """Length and album of each recording, in batches; recordings ListenBrainz lacks are left out."""
        out: dict[str, RecordingInfo] = {}
        for start in range(0, len(recording_mbids), MAX_LOOKUPS_PER_POST):
            chunk = recording_mbids[start : start + MAX_LOOKUPS_PER_POST]
            params = {"recording_mbids": ",".join(chunk), "inc": "release"}
            data = self._json("GET", "/1/metadata/recording/", params=params) or {}
            for mbid, meta in data.items():
                length_ms = (meta.get("recording") or {}).get("length")
                release = meta.get("release") or {}
                cover, cover_release = release.get("caa_id"), release.get("caa_release_mbid")
                out[mbid] = RecordingInfo(
                    round(length_ms / 1000) if length_ms else None,
                    release.get("name") or None,
                    album_artist=release.get("album_artist_name") or None,
                    year=release.get("year") or None,
                    release_mbid=release.get("mbid") or None,
                    release_group_mbid=release.get("release_group_mbid") or None,
                    cover_url=f"{COVER_ART}/release/{cover_release}/{cover}-500.jpg" if cover and cover_release else None,
                )
        return out

    def validate_token(self) -> str | None:
        data = self._json("GET", "/1/validate-token", auth=True)
        return data.get("user_name") if data.get("valid") else None

    def create_playlist(
        self, title: str, description: str, recording_mbids: list[str]
    ) -> str:
        body = {
            "playlist": {
                "title": title,
                "annotation": description,
                "extension": {_JSPF_EXT: {"public": True}},
                "track": _tracks(recording_mbids),
            }
        }
        data = self._json("POST", "/1/playlist/create", json=body, auth=True)
        return data["playlist_mbid"]

    def playlist_track_count(self, playlist_mbid: str) -> int | None:
        resp = self._request("GET", f"/1/playlist/{playlist_mbid}", allow_404=True)
        if resp is None:
            return None
        return len(resp.json()["playlist"]["track"])

    def replace_playlist_tracks(
        self, playlist_mbid: str, recording_mbids: list[str]
    ) -> None:
        """Append the new tracks, then delete the old ones: if adding fails, the old ones stay."""
        self._auth()
        count = self.playlist_track_count(playlist_mbid) or 0
        self._request(
            "POST",
            f"/1/playlist/{playlist_mbid}/item/add",
            json={"playlist": {"track": _tracks(recording_mbids)}},
            auth=True,
        )
        if count > 0:
            self._request(
                "POST",
                f"/1/playlist/{playlist_mbid}/item/delete",
                json={"index": 0, "count": count},
                auth=True,
            )
