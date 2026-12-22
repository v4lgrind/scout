"""Download a run's tracks through slskd, then file them in the discoveries folder with clean tags.

One pass tries every unfinished track of a run: up to 3 files each, a download without progress for
15 min is cancelled, and the pass stops after 2 h. Its state lives in the downloads table and the
pass start in kv, so a restarted container resumes the pass instead of starting it again.
"""

from __future__ import annotations

import errno
import glob
import json
import logging
import os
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

PASS_KEY = "download_pass"  # one pass at a time: the scheduler's download lock serializes them
MAX_PASS_S = 2 * 3600
STALL_S = 15 * 60
POLL_S = 60
FIND_GRACE_S = 5 * 60  # slskd may still be moving a finished file out of its incomplete folder
SLSKD_RETRIES = 10  # slskd unreachable this many times in a row (about 10 min): missing for this pass
MAX_NAME_BYTES = 200  # ext4 allows 255 bytes per name
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_DISC_FOLDER = re.compile(r"(cd|dis[ck])\s*\d+", re.IGNORECASE)


class Slskd(Protocol):
    def search(self, text: str) -> list[SlskdFile]: ...
    def enqueue(self, username: str, filename: str, size: int, destination: str) -> str: ...
    def transfer(self, username: str, transfer_id: str) -> Transfer | None: ...
    def remove(self, username: str, transfer_id: str) -> None: ...


class RecordingSource(Protocol):
    def recording_info(self, recording_mbids: list[str]) -> dict[str, RecordingInfo]: ...


@dataclass(frozen=True)
class Folders:
    incoming: Path  # slskd's download folder, as Scout sees it
    discoveries: Path  # where the tracks are filed for Jellyfin


def _truncate(text: str, max_bytes: int) -> str:
    return text.encode()[:max_bytes].decode(errors="ignore")


def safe_name(name: str, max_bytes: int = MAX_NAME_BYTES) -> str:
    """A file or folder name that stays inside its parent on any system."""
    cleaned = _truncate(_UNSAFE.sub("_", name).strip().lstrip(".").strip(), max_bytes).strip()
    return cleaned or "Unknown"


def safe_file_name(name: str) -> str:
    """Like ``safe_name``, but a long name is cut before its extension, which Jellyfin needs."""
    path = Path(_UNSAFE.sub("_", name))
    suffix = path.suffix if len(path.suffix) <= 6 else ""
    stem = path.name[: len(path.name) - len(suffix)] if suffix else path.name
    return safe_name(stem, MAX_NAME_BYTES - len(suffix.encode())) + suffix


def _unique(path: Path) -> Path:
    n = 2
    candidate = path
    while candidate.exists():
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return candidate


def _remote_parts(filename: str) -> list[str]:
    return [p for p in re.split(r"[\\/]", filename) if p]


def _album_folder(filename: str) -> str:
    """The remote album folder: the file's folder, or its parent for "CD1"-like folders."""
    folders = _remote_parts(filename)[:-1]
    while len(folders) > 1 and _DISC_FOLDER.fullmatch(folders[-1].strip()):
        folders.pop()
    return folders[-1] if folders else "Unknown"


def _destination(suggestion_id: int, attempt: int) -> str:
    """The folder, relative to slskd's downloads folder, Scout asks slskd to put a file in."""
    return f"scout/{suggestion_id}-{attempt}"


def _move(source: Path, target: Path) -> None:
    """Move without ever leaving a partial file under the target name."""
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(source, target)  # same disk: atomic
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    part = target.with_name(target.name + ".part")
    try:
        shutil.copy2(source, part)
        os.replace(part, target)
    except OSError:
        part.unlink(missing_ok=True)
        raise
    try:
        source.unlink()
    except OSError as exc:  # filed all the same; slskd's folder may be read-only for Scout
        logger.warning("Filed %s but could not remove it from slskd's folder: %s", target.name, exc)


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat() if path.is_file() else None
    except OSError:  # removed meanwhile (another tool cleaning slskd's folder)
        return None


def tag_file(
    row: Download,
    path: Path,
    info: RecordingInfo | None,
    fetch_cover: Callable[[str], bytes | None],
    tag: Callable[..., None] = write_tags,
) -> None:
    """Tag a filed track with what ListenBrainz knows of it; a file that cannot be tagged is kept."""
    info = info or RecordingInfo(None, None)
    url = info.cover_url
    try:
        tag(path, artist=row.artist, title=row.title, album=info.album,
            recording_mbid=row.recording_mbid, artist_mbid=row.artist_mbid,
            album_artist=info.album_artist, year=info.year, release_mbid=info.release_mbid,
            release_group_mbid=info.release_group_mbid, cover=lambda: fetch_cover(url) if url else None)
    except TagError as exc:
        logger.warning("%s", exc)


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
        fetch_cover: Callable[[str], bytes | None] = lambda url: None,
    ) -> None:
        self._conn = conn
        self._slskd = slskd
        self._recordings = recordings
        self._folders = folders
        self._now = now
        self._sleep = sleep
        self._tag = tag
        self._fetch_cover = fetch_cover
        self._info: dict[str, RecordingInfo] = {}
        self._candidates: dict[int, list[SlskdFile]] = {}
        self._slskd_failures: dict[int, int] = {}

    def run_pass(self, run_id: int, pass_no: int) -> dict[str, int]:
        """Download the run's unfinished tracks; returns the run's tracks counted by state."""
        started = self._pass_start(run_id, pass_no)
        self._candidates = {}
        self._slskd_failures = {}
        self._info = self._recording_info(run_id)
        while rows := self._rows(run_id):
            if self._now() - started >= MAX_PASS_S:
                for row in rows:
                    if row.status == "downloading":
                        self._follow(row)  # a transfer may have finished since the last check
                self._give_up(self._rows(run_id))
                break
            for row in rows:
                if row.status == "pending":
                    self._start(row)
                else:
                    self._follow(row)
            if self._rows(run_id):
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

    def _update(self, row: Download, **fields: object) -> bool:
        """Save the track's state; False when the row is gone (the user started over)."""
        return downloads.update(self._conn, row.suggestion_id, self._now(), **fields)

    def _slskd_down(self, row: Download, exc: SlskdError) -> None:
        """slskd did not answer: try again at the next check, a few times, then give up."""
        failures = self._slskd_failures.get(row.suggestion_id, 0) + 1
        self._slskd_failures[row.suggestion_id] = failures
        logger.info("slskd failed for %s - %s: %s", row.artist, row.title, exc)
        if failures >= SLSKD_RETRIES:
            self._update(row, status="missing", error=f"slskd: {exc}")

    def _start(self, row: Download) -> None:
        """Enqueue the next file to try, or mark the track missing when none is left."""
        files = self._candidates.get(row.suggestion_id)
        if files is None:
            info = self._info.get(row.recording_mbid)
            try:
                found = self._slskd.search(search_text(row.artist, row.title))
            except SlskdError as exc:
                if exc.transient:
                    self._slskd_down(row, exc)
                else:
                    self._update(row, status="missing", error=f"slskd: {exc}")
                return
            self._slskd_failures.pop(row.suggestion_id, None)  # counts failures in a row
            # shortcut: candidates are kept in memory; after a restart a new search may reorder them.
            files = candidates(found, row.artist, row.title, info.length_s if info else None)
            self._candidates[row.suggestion_id] = files
        attempts = row.attempts
        while attempts < len(files):
            file = files[attempts]
            try:
                transfer_id = self._slskd.enqueue(
                    file.username, file.filename, file.size, _destination(row.suggestion_id, attempts + 1)
                )
            except SlskdError as exc:
                if exc.transient:
                    self._slskd_down(row, exc)  # the same file is tried again: no attempt used
                    return
                logger.info("slskd refused a download from %s: %s", file.username, exc)
                attempts += 1
                continue
            attempts += 1
            self._slskd_failures.pop(row.suggestion_id, None)
            now = self._now()
            if not self._update(row, status="downloading", attempts=attempts, username=file.username,
                                filename=file.filename, size=file.size, transfer_id=transfer_id,
                                started_at=now, progress_at=now, bytes=0, path=None):
                self._slskd_remove(file.username, transfer_id)  # started over meanwhile
            return
        error = "no matching file on Soulseek" if not files else "every download failed"
        self._update(row, status="missing", attempts=attempts, error=error)

    def _follow(self, row: Download) -> None:
        """Check a running download: finished, failed, stalled or progressing."""
        assert row.username and row.transfer_id
        if row.path and Path(row.path).exists():  # filed before a restart, maybe not tagged yet
            self._tag_file(row, Path(row.path))
            self._done(row)
            return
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
            if not self._update(row, bytes=transfer.bytes_transferred, progress_at=self._now()):
                self._drop(row)
        elif self._now() - (row.progress_at or self._now()) > STALL_S:
            self._next_file(row)

    def _slskd_remove(self, username: str, transfer_id: str) -> None:
        try:
            self._slskd.remove(username, transfer_id)
        except SlskdError as exc:
            logger.info("Could not remove a transfer from slskd: %s", exc)

    def _drop(self, row: Download) -> None:
        if row.username and row.transfer_id:
            self._slskd_remove(row.username, row.transfer_id)

    def _next_file(self, row: Download) -> None:
        self._drop(row)
        self._update(row, status="pending", transfer_id=None)

    def _done(self, row: Download) -> None:
        self._drop(row)
        self._update(row, status="done", error=None)

    def _finish(self, row: Download) -> None:
        source = self._locate(row)
        if source is None:
            if self._now() - (row.progress_at or 0) < FIND_GRACE_S:
                return  # look again at the next check
            logger.warning("Finished file not found in slskd's folder: %s", row.filename)
            self._next_file(row)
            return
        assert row.filename
        info = self._info.get(row.recording_mbid)
        album = info.album if info and info.album else _album_folder(row.filename)
        target = _unique(
            self._folders.discoveries / safe_name(row.artist) / safe_name(album) / safe_file_name(source.name)
        )
        # The path is saved first: a restart right after the move finds the file instead of losing it.
        if not self._update(row, path=str(target)):
            self._drop(row)  # started over: the file stays in slskd's folder
            return
        try:
            _move(source, target)
        except OSError as exc:
            logger.warning("Could not move %s to %s: %s", source, target, exc)
            self._drop(row)
            self._update(row, status="missing", path=None, error=f"could not file the download: {exc}")
            return
        if source.parent != self._folders.incoming:
            try:
                source.parent.rmdir()  # only when empty
            except OSError:
                pass
        self._tag_file(row, target)
        self._done(row)

    def _tag_file(self, row: Download, path: Path) -> None:
        tag_file(row, path, self._info.get(row.recording_mbid), self._fetch_cover, self._tag)

    def _locate(self, row: Download) -> Path | None:
        """The finished file in slskd's folder, written since the download started: in the folder
        Scout asked slskd for, else (an older pass) at slskd's default place or anywhere with the same
        size and name (slskd adds "_<n>" to the name when it already exists)."""
        assert row.filename
        parts = _remote_parts(row.filename)
        name = Path(parts[-1])
        since = (row.started_at or 0) - 60

        def fresh(path: Path) -> os.stat_result | None:
            st = _stat(path)
            return st if st and st.st_size == row.size and st.st_mtime >= since else None

        asked = self._folders.incoming / _destination(row.suggestion_id, row.attempts)
        if asked.is_dir():
            for path in sorted(asked.iterdir()):
                if fresh(path):
                    return path
        default = self._folders.incoming / (parts[-2] if len(parts) > 1 else "") / name.name
        if fresh(default):
            return default
        found = []
        for path in self._folders.incoming.rglob(f"{glob.escape(name.stem)}*{glob.escape(name.suffix)}"):
            st = fresh(path)
            if st and (path.stem == name.stem or re.fullmatch(re.escape(name.stem) + r"_\d+", path.stem)):
                found.append((st.st_mtime, path))
        return max(found)[1] if found else None

    def _give_up(self, rows: list[Download]) -> None:
        for row in rows:
            self._drop(row)
            self._update(row, status="missing", error="time limit reached")

