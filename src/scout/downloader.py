"""Download a run's tracks through slskd, then file them in the discoveries folder with clean tags.

One pass tries every unfinished track of a run: up to 3 files each, a download without progress for
15 min is cancelled, and the pass stops after 2 h. Its state lives in the downloads table and the
pass start in kv, so a restarted container resumes the pass instead of starting it again.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from scout import downloads
from scout.db import kv_get, kv_set
from scout.downloads import Download
from scout.listenbrainz import RecordingInfo
from scout.picker import candidates, search_text
from scout.slskd import SlskdError, SlskdFile, Transfer
from scout.tags import TagError, write_tags

logger = logging.getLogger(__name__)

PASS_KEY = "download_pass"
MAX_PASS_S = 2 * 3600
STALL_S = 15 * 60
POLL_S = 60
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


class Slskd(Protocol):
    def search(self, text: str) -> list[SlskdFile]: ...
    def enqueue(self, username: str, filename: str, size: int) -> str: ...
    def transfer(self, username: str, transfer_id: str) -> Transfer | None: ...
    def remove(self, username: str, transfer_id: str) -> None: ...


class RecordingSource(Protocol):
    def recording_info(self, recording_mbids: list[str]) -> dict[str, RecordingInfo]: ...


@dataclass(frozen=True)
class Folders:
    incoming: Path  # slskd's download folder, as Scout sees it
    discoveries: Path  # where the tracks are filed for Jellyfin


def safe_name(name: str) -> str:
    """A file or folder name that stays inside its parent on any system."""
    cleaned = _UNSAFE.sub("_", name).strip().lstrip(".").strip()[:150]
    return cleaned or "Unknown"


def _unique(path: Path) -> Path:
    n = 2
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return candidate


def _remote_name(filename: str) -> str:
    return re.split(r"[\\/]", filename)[-1]


class Downloader:
    def __init__(
        self,
        conn: sqlite3.Connection,
        slskd: Slskd,
        recordings: RecordingSource,
        folders: Folders,
        now: Callable[[], int] = lambda: int(time.time()),
        sleep: Callable[[float], None] = time.sleep,
        tag: Callable[..., None] = write_tags,
    ) -> None:
        self._conn = conn
        self._slskd = slskd
        self._recordings = recordings
        self._folders = folders
        self._now = now
        self._sleep = sleep
        self._tag = tag
        self._info: dict[str, RecordingInfo] = {}
        self._candidates: dict[int, list[SlskdFile]] = {}

    def run_pass(self, run_id: int, pass_no: int) -> dict[str, int]:
        """Download the run's unfinished tracks; returns the run's tracks counted by state."""
        started = self._pass_start(run_id, pass_no)
        self._candidates = {}
        self._info = self._recording_info(run_id)
        while rows := self._rows(run_id):
            if self._now() - started >= MAX_PASS_S:
                self._give_up(rows)
                break
            for row in rows:
                if row.status == "pending":
                    self._start(row)
                else:
                    self._follow(row)
            if any(r.status == "downloading" for r in self._rows(run_id)):
                self._sleep(POLL_S)
        self._conn.execute("DELETE FROM kv WHERE key = ?", (PASS_KEY,))
        self._conn.commit()
        return downloads.summary(self._conn, run_id)

    def _pass_start(self, run_id: int, pass_no: int) -> int:
        saved = json.loads(kv_get(self._conn, PASS_KEY) or "{}")
        if saved.get("run_id") == run_id and saved.get("pass_no") == pass_no:
            return int(saved["started_at"])
        started = self._now()
        kv_set(self._conn, PASS_KEY, json.dumps({"run_id": run_id, "pass_no": pass_no, "started_at": started}))
        return started

    def _rows(self, run_id: int) -> list[Download]:
        return [r for r in downloads.unfinished(self._conn) if r.run_id == run_id]

    def _recording_info(self, run_id: int) -> dict[str, RecordingInfo]:
        mbids = [r.recording_mbid for r in self._rows(run_id)]
        try:
            return self._recordings.recording_info(mbids) if mbids else {}
        except Exception:
            logger.warning("Could not read recording lengths from ListenBrainz", exc_info=True)
            return {}

    def _update(self, row: Download, **fields: object) -> None:
        downloads.update(self._conn, row.suggestion_id, self._now(), **fields)

    def _start(self, row: Download) -> None:
        """Enqueue the next file to try, or mark the track missing when none is left."""
        files = self._candidates.get(row.suggestion_id)
        if files is None:
            info = self._info.get(row.recording_mbid)
            try:
                found = self._slskd.search(search_text(row.artist, row.title))
            except SlskdError as exc:
                self._update(row, status="missing", error=f"slskd: {exc}")
                return
            # shortcut: candidates are kept in memory; after a restart a new search may reorder them.
            files = candidates(found, row.artist, row.title, info.length_s if info else None)
            self._candidates[row.suggestion_id] = files
        attempts = row.attempts
        while attempts < len(files):
            file = files[attempts]
            attempts += 1
            try:
                transfer_id = self._slskd.enqueue(file.username, file.filename, file.size)
            except SlskdError as exc:
                logger.info("slskd refused a download from %s: %s", file.username, exc)
                continue
            now = self._now()
            self._update(row, status="downloading", attempts=attempts, username=file.username,
                         filename=file.filename, size=file.size, transfer_id=transfer_id,
                         started_at=now, progress_at=now, bytes=0)
            return
        error = "no matching file on Soulseek" if not files else "every download failed"
        self._update(row, status="missing", attempts=attempts, error=error)

    def _follow(self, row: Download) -> None:
        """Check a running download: finished, failed, stalled or progressing."""
        assert row.username and row.transfer_id
        try:
            transfer = self._slskd.transfer(row.username, row.transfer_id)
        except SlskdError as exc:
            logger.info("Could not read a transfer from slskd: %s", exc)
            return  # try again at the next check
        if transfer is not None and transfer.done:
            self._finish(row)
        elif transfer is None or transfer.failed:
            self._next_file(row)
        elif transfer.bytes_transferred > (row.bytes or 0):
            self._update(row, bytes=transfer.bytes_transferred, progress_at=self._now())
        elif self._now() - (row.progress_at or self._now()) > STALL_S:
            self._next_file(row)

    def _drop(self, row: Download) -> None:
        if row.username and row.transfer_id:
            try:
                self._slskd.remove(row.username, row.transfer_id)
            except SlskdError as exc:
                logger.info("Could not remove a transfer from slskd: %s", exc)

    def _next_file(self, row: Download) -> None:
        self._drop(row)
        self._update(row, status="pending", transfer_id=None)

    def _finish(self, row: Download) -> None:
        source = self._locate(row)
        if source is None:
            self._drop(row)
            self._update(row, status="missing", error="finished file not found in slskd's folder")
            return
        info = self._info.get(row.recording_mbid)
        album = info.album if info and info.album else source.parent.name
        target = _unique(
            self._folders.discoveries / safe_name(row.artist) / safe_name(album) / safe_name(source.name)
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(source, target)
        try:
            self._tag(target, artist=row.artist, title=row.title, album=info.album if info else None,
                      recording_mbid=row.recording_mbid, artist_mbid=row.artist_mbid)
        except TagError as exc:
            logger.warning("%s", exc)
        self._drop(row)
        self._update(row, status="done", path=str(target), error=None)

    def _locate(self, row: Download) -> Path | None:
        """The finished file in slskd's folder: same name and size, else (renamed by slskd) same size
        and extension, written since the download started."""
        assert row.filename
        name = _remote_name(row.filename)
        suffix = Path(name).suffix.lower()
        files = [p for p in self._folders.incoming.rglob("*") if p.is_file() and p.stat().st_size == row.size]
        named = [p for p in files if p.name == name]
        renamed = [p for p in files if p.suffix.lower() == suffix and p.stat().st_mtime >= (row.started_at or 0) - 60]
        found = named or renamed
        return max(found, key=lambda p: p.stat().st_mtime) if found else None

    def _give_up(self, rows: list[Download]) -> None:
        for row in rows:
            self._drop(row)
            self._update(row, status="missing", error="time limit reached")
