"""Publish the weekly playlist: supersede unfetched suggestions, then create or replace the playlist."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .db import kv_get, kv_set
from .listenbrainz import ListenBrainzClient
from .models import Accepted
from .settings import Settings

PLAYLIST_KEY = "playlist_mbid"
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


@dataclass
class PublishResult:
    playlist_mbid: str
    recreated: bool


def last_explo_fetch(now: datetime, day: str, hhmm: str, tz: str) -> datetime:
    """Most recent ``day hh:mm`` in ``tz`` that is not after ``now``."""
    local = now.astimezone(ZoneInfo(tz))
    hour, minute = (int(x) for x in hhmm.split(":"))
    back = (local.weekday() - _WEEKDAYS.index(day.strip().lower()[:3])) % 7
    fetch = (local - timedelta(days=back)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    if fetch > local:
        fetch -= timedelta(days=7)
    return fetch


def publish_playlist(
    conn: sqlite3.Connection,
    lb: ListenBrainzClient,
    settings: Settings,
    tracks: list[Accepted],
    run_id: int,
    now: datetime,
) -> PublishResult:
    now_ts = int(now.timestamp())
    fetch_ts = int(
        last_explo_fetch(
            now,
            str(settings.get("explo_fetch_day")),
            str(settings.get("explo_fetch_time")),
            str(settings.get("timezone")),
        ).timestamp()
    )
    title = str(settings.get("playlist_title"))
    description = str(settings.get("playlist_description"))
    recordings = [a.track.recording_mbid for a in tracks]

    # ListenBrainz first: if it fails, the database is left untouched.
    mbid = kv_get(conn, PLAYLIST_KEY)
    recreated = False
    if mbid is None:
        mbid = lb.create_playlist(title, description, recordings)
    elif lb.playlist_track_count(mbid) is None:
        mbid = lb.create_playlist(title, description, recordings)
        recreated = True
    else:
        lb.replace_playlist_tracks(mbid, recordings)

    # Suggestions published since Explo's last fetch were never downloaded: no verdict for them.
    conn.execute(
        "UPDATE suggestions SET verdict = 'void', verdict_signal = 'superseded', verdict_at = ? "
        "WHERE verdict = 'pending' AND published_at > ?",
        (now_ts, fetch_ts),
    )
    conn.execute("UPDATE suggestions SET published_at = ? WHERE run_id = ?", (now_ts, run_id))
    kv_set(conn, PLAYLIST_KEY, mbid)  # commits
    return PublishResult(mbid, recreated)
