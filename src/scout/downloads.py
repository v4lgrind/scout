"""The download state of each suggested track, so a download pass can resume after a restart."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

_COLUMNS = frozenset({
    "status", "pass_no", "attempts", "username", "filename", "size", "transfer_id",
    "started_at", "progress_at", "bytes", "path", "error",
})
UNFINISHED = ("pending", "downloading")


@dataclass(frozen=True)
class Download:
    suggestion_id: int
    run_id: int
    artist: str
    artist_mbid: str
    title: str
    recording_mbid: str
    status: str
    pass_no: int
    attempts: int
    username: str | None
    filename: str | None
    size: int | None
    transfer_id: str | None
    started_at: int | None
    progress_at: int | None
    bytes: int | None
    path: str | None
    error: str | None
    updated_at: int


_SELECT = (
    "SELECT d.suggestion_id, s.run_id, s.artist_name AS artist, s.artist_mbid, s.title, s.recording_mbid, d.status, "
    "d.pass_no, d.attempts, d.username, d.filename, d.size, d.transfer_id, d.started_at, d.progress_at, "
    "d.bytes, d.path, d.error, d.updated_at FROM downloads d JOIN suggestions s ON s.id = d.suggestion_id"
)


def queue(conn: sqlite3.Connection, run_id: int, now_ts: int) -> int:
    """Add the run's tracks as pending downloads (tracks already queued are left alone)."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO downloads (suggestion_id, updated_at) SELECT id, ? FROM suggestions WHERE run_id = ?",
        (now_ts, run_id),
    )
    conn.commit()
    return cur.rowcount


def unfinished(conn: sqlite3.Connection) -> list[Download]:
    rows = conn.execute(
        f"{_SELECT} WHERE d.status IN ({','.join('?' * len(UNFINISHED))}) ORDER BY d.suggestion_id",
        UNFINISHED,
    )
    return [Download(**dict(r)) for r in rows]


def filed(conn: sqlite3.Connection) -> list[Download]:
    """Every downloaded track, of any run, with where it was filed."""
    rows = conn.execute(f"{_SELECT} WHERE d.status = 'done' AND d.path IS NOT NULL ORDER BY d.suggestion_id")
    return [Download(**dict(r)) for r in rows]


def update(conn: sqlite3.Connection, suggestion_id: int, now_ts: int, **fields: object) -> bool:
    """Change a track's download state; False if the row is gone (the user started over)."""
    unknown = set(fields) - _COLUMNS
    if unknown or not fields:
        raise ValueError(f"unknown or missing download fields: {sorted(unknown)}")
    assignments = ", ".join(f"{name} = ?" for name in fields)
    cur = conn.execute(
        f"UPDATE downloads SET {assignments}, updated_at = ? WHERE suggestion_id = ?",
        (*fields.values(), now_ts, suggestion_id),
    )
    conn.commit()
    return cur.rowcount == 1


def retry_missing(conn: sqlite3.Connection, run_id: int, pass_no: int, now_ts: int) -> int:
    """Put the run's missing tracks back in the queue for pass ``pass_no``."""
    cur = conn.execute(
        "UPDATE downloads SET status = 'pending', pass_no = ?, attempts = 0, username = NULL, filename = NULL, "
        "size = NULL, transfer_id = NULL, started_at = NULL, progress_at = NULL, bytes = NULL, error = NULL, "
        "updated_at = ? WHERE status = 'missing' "
        "AND suggestion_id IN (SELECT id FROM suggestions WHERE run_id = ? AND verdict = 'pending')",
        (pass_no, now_ts, run_id),
    )
    conn.commit()
    return cur.rowcount


def unfinished_passes(conn: sqlite3.Connection) -> list[tuple[int, int]]:
    """(run, pass) of the tracks still queued or downloading, oldest run first."""
    rows = conn.execute(
        "SELECT s.run_id, max(d.pass_no) FROM downloads d JOIN suggestions s ON s.id = d.suggestion_id "
        "WHERE d.status IN ('pending', 'downloading') GROUP BY s.run_id ORDER BY s.run_id"
    )
    return [(r[0], r[1]) for r in rows]


def runs_with_missing(conn: sqlite3.Connection, pass_no: int) -> list[int]:
    """Runs whose last pass was ``pass_no`` and left tracks missing."""
    rows = conn.execute(
        "SELECT DISTINCT s.run_id FROM downloads d JOIN suggestions s ON s.id = d.suggestion_id "
        "WHERE d.status = 'missing' AND d.pass_no = ? AND s.verdict = 'pending' ORDER BY s.run_id",
        (pass_no,),
    )
    return [r[0] for r in rows]


def latest_run(conn: sqlite3.Connection) -> int | None:
    """The newest run with downloads: the one the Jellyfin playlist shows."""
    return conn.execute(
        "SELECT max(s.run_id) FROM downloads d JOIN suggestions s ON s.id = d.suggestion_id"
    ).fetchone()[0]


def give_up(conn: sqlite3.Connection, run_id: int, error: str, now_ts: int) -> None:
    """Mark the run's unfinished tracks missing (a crashed pass) and forget the pass."""
    conn.execute(
        "UPDATE downloads SET status = 'missing', error = ?, updated_at = ? WHERE status IN ('pending', 'downloading') "
        "AND suggestion_id IN (SELECT id FROM suggestions WHERE run_id = ?)",
        (error, now_ts, run_id),
    )
    conn.execute("DELETE FROM kv WHERE key = 'download_pass'")
    conn.commit()


def done_paths(conn: sqlite3.Connection, run_id: int) -> list[str]:
    """Where the run's downloaded tracks were filed, in playlist order."""
    rows = conn.execute(
        "SELECT d.path FROM downloads d JOIN suggestions s ON s.id = d.suggestion_id "
        "WHERE s.run_id = ? AND d.status = 'done' AND d.path IS NOT NULL ORDER BY s.id",
        (run_id,),
    ).fetchall()
    return [r[0] for r in rows]


def summary(conn: sqlite3.Connection, run_id: int) -> dict[str, int]:
    rows = conn.execute(
        "SELECT d.status, count(*) FROM downloads d JOIN suggestions s ON s.id = d.suggestion_id "
        "WHERE s.run_id = ? GROUP BY d.status",
        (run_id,),
    )
    return {status: n for status, n in rows}
