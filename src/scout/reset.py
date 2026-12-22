"""Forget every recommendation, to start learning again from scratch."""

from __future__ import annotations

import sqlite3

# Children before parents: downloads reference suggestions; suggestions, rejections and seeds reference runs.
RESET_TABLES = ("downloads", "suggestions", "rejections", "seeds_used", "runs")


def reset_recommendations(conn: sqlite3.Connection) -> dict[str, int]:
    """Delete runs, suggestions (with their verdicts, exclusions and download states), rejections
    and used seeds.

    Settings, the password, the listening history, the MusicBrainz cache and the playlist MBID
    are kept, so the next run publishes to the same playlist. Returns the deleted row counts
    the interface shows (download states are not counted: they follow their suggestions).
    """
    counts: dict[str, int] = {}
    with conn:
        conn.execute("DELETE FROM kv WHERE key IN ('download_pass', 'run_progress')")  # their run ids are about to be reused
        for table in RESET_TABLES:
            counts[table] = conn.execute(f"DELETE FROM {table}").rowcount
    return {t: counts[t] for t in ("runs", "suggestions", "rejections", "seeds_used")}
