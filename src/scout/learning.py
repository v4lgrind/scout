"""Learning signals: observations, verdicts and exclusions for past suggestions."""

from __future__ import annotations

import sqlite3

from .history import artist_listen_count, recording_listen_count
from .library import in_discoveries, track_matches
from .models import LibTrack
from .normalize import norm_name
from .selection import Exclusions

VERDICT_WINDOW = 30 * 86400
EXCLUSION_WINDOW = 56 * 86400
NEW_SUCCESS_LISTENS = 3
KNOWN_SUCCESS_LISTENS = 2
PENDING_WINDOW = VERDICT_WINDOW

_PENDING_PUBLISHED = "verdict = 'pending' AND published_at IS NOT NULL"


def update_observations(
    conn: sqlite3.Connection, library: list[LibTrack], discoveries_path: str, now_ts: int
) -> None:
    rows = conn.execute(
        "SELECT id, artist_name, title, recording_mbid, seen_at, liked_at "
        f"FROM suggestions WHERE {_PENDING_PUBLISHED}"
    ).fetchall()
    downloaded = {r[0] for r in conn.execute("SELECT suggestion_id FROM downloads WHERE status = 'done'")}
    for r in rows:
        matches = [
            t
            for t in library
            if track_matches(t, r["artist_name"], r["title"], r["recording_mbid"])
        ]
        liked = any(t.favorite for t in matches)
        seen = liked or r["id"] in downloaded or any(in_discoveries(t, discoveries_path) for t in matches)
        if liked and r["liked_at"] is None:
            conn.execute("UPDATE suggestions SET liked_at = ? WHERE id = ?", (now_ts, r["id"]))
        if seen and r["seen_at"] is None:
            conn.execute("UPDATE suggestions SET seen_at = ? WHERE id = ?", (now_ts, r["id"]))
    conn.commit()


def evaluate_verdicts(
    conn: sqlite3.Connection, now_ts: int, library_configured: bool, allow_timeouts: bool = True
) -> dict[str, int]:
    """Decide pending verdicts. Without ``allow_timeouts`` (listening history possibly
    incomplete), expired suggestions stay pending instead of becoming failure/void."""
    counts = {"success": 0, "failure": 0, "void": 0}
    rows = conn.execute(
        "SELECT id, category, artist_name, artist_mbid, title, recording_mbid, published_at, seen_at, liked_at, "
        "(SELECT status FROM downloads WHERE suggestion_id = suggestions.id) AS download_status "
        f"FROM suggestions WHERE {_PENDING_PUBLISHED}"
    ).fetchall()
    for r in rows:
        start = r["published_at"]
        end = start + VERDICT_WINDOW
        if r["category"] == "new":
            listens = artist_listen_count(conn, r["artist_mbid"], r["artist_name"], start, end)
            needed = NEW_SUCCESS_LISTENS
        else:
            listens = recording_listen_count(
                conn, r["recording_mbid"], r["artist_name"], r["title"], start, end
            )
            needed = KNOWN_SUCCESS_LISTENS
        if r["liked_at"] is not None:
            result: tuple[str, str] | None = ("success", "favorite")
        elif listens >= needed:
            result = ("success", "relisten")
        elif now_ts >= end and allow_timeouts:
            never_arrived = r["download_status"] == "missing" and r["seen_at"] is None
            if never_arrived or (library_configured and r["seen_at"] is None):
                result = ("void", "never_downloaded")
            else:
                result = ("failure", "timeout")
        else:
            result = None
        if result is None:
            continue
        conn.execute(
            "UPDATE suggestions SET verdict = ?, verdict_signal = ?, verdict_at = ? WHERE id = ?",
            (result[0], result[1], now_ts, r["id"]),
        )
        counts[result[0]] += 1
    conn.commit()
    return counts


def load_exclusions(conn: sqlite3.Connection, now_ts: int) -> Exclusions:
    mbids: set[str] = set()
    names: set[str] = set()
    rows = conn.execute(
        "SELECT artist_name, artist_mbid FROM suggestions WHERE category = 'new' AND ("
        "(verdict = 'failure' AND verdict_at >= ?) "
        "OR (verdict = 'pending' AND published_at >= ?))",
        (now_ts - EXCLUSION_WINDOW, now_ts - PENDING_WINDOW),
    )
    for name, mbid in rows:
        if key := norm_name(name):
            names.add(key)
        if mbid:
            mbids.add(mbid)
    recordings = {
        r[0]
        for r in conn.execute(
            "SELECT recording_mbid FROM suggestions "
            "WHERE category = 'known' AND verdict = 'failure' AND recording_mbid IS NOT NULL"
        )
    }
    return Exclusions(mbids, names, recordings)


def recent_successes(conn: sqlite3.Connection, limit: int = 20) -> list[str]:
    rows = conn.execute(
        "SELECT artist_name FROM suggestions WHERE verdict = 'success' "
        "GROUP BY artist_name ORDER BY MAX(verdict_at) DESC, artist_name LIMIT ?",
        (limit,),
    )
    return [r[0] for r in rows]


def success_artists(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT DISTINCT artist_mbid, artist_name FROM suggestions "
        "WHERE category = 'new' AND verdict = 'success'"
    )
    return [(r[0], r[1]) for r in rows]


def recently_used_seeds(conn: sqlite3.Connection, now_ts: int, weeks: int = 3) -> set[str]:
    rows = conn.execute(
        "SELECT DISTINCT name_norm FROM seeds_used WHERE used_at >= ?",
        (now_ts - weeks * 7 * 86400,),
    )
    return {r[0] for r in rows if r[0]}
