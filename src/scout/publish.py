"""Publish the weekly playlist: supersede unfetched suggestions, then create or replace the playlist."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from .db import kv_get, kv_set
from .listenbrainz import ListenBrainzClient
from .models import Accepted
from .settings import Settings

PLAYLIST_KEY = "playlist_mbid"


@dataclass
class PublishResult:
    playlist_mbid: str
    recreated: bool


def publish_playlist(
    conn: sqlite3.Connection,
    lb: ListenBrainzClient,
    settings: Settings,
    tracks: list[Accepted],
    run_id: int,
    now: datetime,
) -> PublishResult:
    now_ts = int(now.timestamp())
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

    # Tracks Scout could not download leave the playlist unheard: no verdict for them.
    conn.execute(
        "UPDATE suggestions SET verdict = 'void', verdict_signal = 'superseded', verdict_at = ? "
        "WHERE verdict = 'pending' AND run_id != ? AND id IN "
        "(SELECT suggestion_id FROM downloads WHERE status = 'missing')",
        (now_ts, run_id),
    )
    conn.execute("UPDATE suggestions SET published_at = ? WHERE run_id = ?", (now_ts, run_id))
    kv_set(conn, PLAYLIST_KEY, mbid)  # commits
    return PublishResult(mbid, recreated)
