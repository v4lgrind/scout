"""One download pass of a run, then the Jellyfin side: scan, wait for the files, playlist "Scout"."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scout import downloads
from scout.db import connect, kv_get
from scout.downloader import PASS_KEY, Downloader, Folders
from scout.housekeeping import configured_root
from scout.library import JellyfinLibrary, LibraryUnavailable
from scout.pipeline import Deps
from scout.slskd import SlskdClient

logger = logging.getLogger(__name__)

PLAYLIST_NAME = "Scout"
INDEX_WAIT_S = 10 * 60  # Jellyfin scans in the background: wait this long for the new files
INDEX_POLL_S = 30


@dataclass
class JobResult:
    done: int
    total: int
    in_jellyfin: int | None  # None when Jellyfin is not configured or did not answer


def folders(deps: Deps) -> Folders:
    return Folders(Path(str(deps.settings.get("slskd_downloads_path"))), configured_root(deps.settings))


def slskd_client(deps: Deps) -> SlskdClient:
    assert deps.http is not None
    return SlskdClient(deps.http, str(deps.settings.get("slskd_url")), str(deps.settings.get("slskd_api_key")))


def run(
    deps: Deps,
    run_id: int,
    pass_no: int,
    update_playlist: bool = True,
    sleep: Callable[[float], None] = time.sleep,
    downloader: Downloader | None = None,
) -> JobResult:
    """Download the run's queued tracks, then put the downloaded ones in the Jellyfin playlist."""
    if downloader is None and not folders(deps).incoming.is_dir():
        raise FileNotFoundError(f"slskd's downloads folder {folders(deps).incoming} is not mounted in Scout")
    conn = _own_connection(deps.conn)
    try:
        downloader = downloader or Downloader(conn, slskd_client(deps), deps.lb, folders(deps), sleep=sleep)
        counts = downloader.run_pass(run_id, pass_no)
        done_paths = downloads.done_paths(conn, run_id)
    finally:
        if conn is not deps.conn:
            conn.close()
    in_jellyfin = None
    if update_playlist and isinstance(deps.library, JellyfinLibrary) and done_paths:
        in_jellyfin = _publish_to_jellyfin(deps.library, done_paths, sleep)
    return JobResult(counts.get("done", 0), sum(counts.values()), in_jellyfin)


def _own_connection(shared: sqlite3.Connection) -> sqlite3.Connection:
    """A connection of the job's own for the database file: a 2 h pass then never commits halfway
    through a web request's transaction (in-memory databases, in tests, are shared)."""
    path = shared.execute("PRAGMA database_list").fetchone()["file"]
    return connect(path) if path else shared


def _publish_to_jellyfin(library: JellyfinLibrary, paths: list[str], sleep: Callable[[float], None]) -> int | None:
    """Scan, wait until Jellyfin knows the files, then replace the playlist; the tracks found."""
    try:
        library.refresh()
        waited = 0.0
        while True:
            # shortcut: lists the whole library each time; filter by folder if libraries get huge.
            by_path = {t.path: t.item_id for t in library.tracks()}
            found = [by_path[p] for p in paths if p in by_path]
            if len(found) == len(paths) or waited >= INDEX_WAIT_S:
                break
            sleep(INDEX_POLL_S)
            waited += INDEX_POLL_S
        if found:
            library.replace_playlist(PLAYLIST_NAME, found)
        return len(found)
    except LibraryUnavailable:
        logger.warning("Could not update the Jellyfin playlist", exc_info=True)
        return None


def resumable(deps: Deps) -> tuple[int, int] | None:
    """The (run, pass) a restart interrupted, if any."""
    saved = json.loads(kv_get(deps.conn, PASS_KEY) or "{}")
    if "run_id" in saved and "pass_no" in saved:
        return int(saved["run_id"]), int(saved["pass_no"])
    return None
