import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from music_recommander.models import Listen

_JSPF_EXT = "https://musicbrainz.org/doc/jspf#playlist"
_RECORDING_URL = "https://musicbrainz.org/recording/"
_BACKOFF = (2, 4, 8)
_MAX_RATE_SLEEP = 60


class ListenBrainzError(Exception):
    pass


class ListenBrainzUnavailable(ListenBrainzError):
    pass


@dataclass(frozen=True)
class PopularRecording:
    recording_mbid: str
    title: str
    listen_count: int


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
