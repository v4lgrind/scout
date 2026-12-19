"""slskd (Soulseek) API client: search for files, download them, follow the transfers."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

SEARCH_TIMEOUT_MS = 15_000
RESPONSE_LIMIT = 100  # the search ends as soon as 100 peers answered
SEARCH_WAIT_S = 45
STOP_WAIT_S = 15
POLL_S = 3
BUSY_RETRIES = 5
_FAILED_STATES = ("Errored", "Rejected", "Cancelled", "TimedOut", "Aborted")


class SlskdError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class SlskdFile:
    """A file offered by a peer, with what helps choose the peer (free slot, queue, speed)."""

    username: str
    filename: str
    size: int
    extension: str
    bit_rate: int | None
    length_s: int | None
    locked: bool
    free_slot: bool
    queue_length: int
    upload_speed: int


@dataclass(frozen=True)
class Transfer:
    id: str
    state: str
    bytes_transferred: int

    @property
    def done(self) -> bool:
        return "Succeeded" in self.state

    @property
    def failed(self) -> bool:
        return any(word in self.state for word in _FAILED_STATES)


def _files(response: dict[str, Any]) -> list[SlskdFile]:
    return [
        SlskdFile(
            username=response.get("username", ""),
            filename=f.get("filename", ""),
            size=int(f.get("size") or 0),
            extension=(f.get("extension") or f.get("filename", "").rsplit(".", 1)[-1]).lower().lstrip("."),
            bit_rate=f.get("bitRate"),
            length_s=f.get("length"),
            locked=bool(f.get("isLocked")),
            free_slot=bool(response.get("hasFreeUploadSlot")),
            queue_length=int(response.get("queueLength") or 0),
            upload_speed=int(response.get("uploadSpeed") or 0),
        )
        for f in response.get("files") or []
    ]


class SlskdClient:
    # slskd answers 429 to a second search creation while one is in progress: one process-wide lock.
    _create_lock = threading.Lock()

    def __init__(
        self,
        http: httpx.Client,
        url: str,
        api_key: str,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http
        self._base = url.rstrip("/") + "/api/v0"
        self._headers = {"X-API-Key": api_key}
        self._sleep = sleep

    def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        try:
            resp = self._http.request(method, self._base + path, headers=self._headers, **kw)
            resp.raise_for_status()
            return resp
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise SlskdError(f"slskd answered {status} to {method} {path}", status) from exc
        except httpx.HTTPError as exc:
            raise SlskdError(f"slskd request failed: {type(exc).__name__}") from exc

    def _json(self, method: str, path: str, **kw: Any) -> Any:
        resp = self._request(method, path, **kw)
        try:
            return resp.json() if resp.content else None
        except ValueError as exc:
            raise SlskdError(f"slskd sent invalid JSON to {method} {path}") from exc

    def check(self) -> None:
        """Raise SlskdError if slskd is unreachable or refuses the API key."""
        self._request("GET", "/searches")

    def search(self, text: str) -> list[SlskdFile]:
        """Files offered for ``text``, once the search is over. The search is always deleted."""
        search_id = self._create_search(text)
        path = f"/searches/{search_id}"
        try:
            if not self._wait_complete(path, SEARCH_WAIT_S):
                # Responses are only returned once the search is over: stop it, then wait.
                self._request("PUT", path)
                self._wait_complete(path, STOP_WAIT_S)
            responses = self._json("GET", f"{path}/responses") or []
        finally:
            try:
                self._request("DELETE", path)
            except SlskdError:
                pass  # a leftover search only clutters slskd's list
        return [f for r in responses for f in _files(r)]

    def _create_search(self, text: str) -> str:
        body = {"searchText": text, "searchTimeout": SEARCH_TIMEOUT_MS, "responseLimit": RESPONSE_LIMIT}
        with self._create_lock:
            for attempt in range(1, BUSY_RETRIES + 1):
                try:
                    return str(self._json("POST", "/searches", json=body)["id"])
                except SlskdError as exc:
                    if exc.status != 429 or attempt == BUSY_RETRIES:
                        raise
                    self._sleep(attempt)
                except (KeyError, TypeError) as exc:
                    raise SlskdError("slskd did not return a search id") from exc
        raise AssertionError("unreachable")

    def _wait_complete(self, path: str, seconds: float) -> bool:
        for _ in range(max(1, int(seconds // POLL_S))):
            self._sleep(POLL_S)
            if (self._json("GET", path) or {}).get("isComplete"):
                return True
        return False

    def enqueue(self, username: str, filename: str, size: int) -> None:
        """Ask slskd to download one file from ``username``."""
        self._request("POST", f"/transfers/downloads/{username}", json=[{"filename": filename, "size": size}])

    def transfer(self, username: str, filename: str) -> Transfer | None:
        """The download of ``filename`` from ``username``, or None if slskd does not know it."""
        try:
            data = self._json("GET", f"/transfers/downloads/{username}") or {}
        except SlskdError as exc:
            if exc.status == 404:
                return None
            raise
        for directory in data.get("directories") or []:
            for f in directory.get("files") or []:
                if f.get("filename") == filename:
                    return Transfer(str(f.get("id")), str(f.get("state", "")), int(f.get("bytesTransferred") or 0))
        return None

    def remove(self, username: str, transfer_id: str) -> None:
        """Cancel the download if it still runs, and drop it from slskd's list."""
        self._request("DELETE", f"/transfers/downloads/{username}/{transfer_id}", params={"remove": "true"})
