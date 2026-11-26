"""Listening history: sync from ListenBrainz and query helpers."""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass

from .db import kv_get, kv_set
from .listenbrainz import ListenBrainzClient
from .models import ArtistCount
from .normalize import norm_name, norm_title

_BACKFILL_KEY = "history_backfill_complete"

# Listens credited to an artist: same matching rule everywhere.
_ARTIST_MATCH = (
    "l.id IN (SELECT listen_id FROM listen_artists WHERE artist_mbid = ? OR name_norm = ?)"
)


def latest_listen_ts(conn: sqlite3.Connection) -> int | None:
    return conn.execute("SELECT MAX(listened_at) FROM listens").fetchone()[0]


def _page_back(
    conn: sqlite3.Connection,
    lb: ListenBrainzClient,
    user: str,
    max_ts: int | None,
    stop_ts: int | None,
) -> tuple[int, bool]:
    """Page backwards from max_ts. Returns (inserted, reached_empty_page)."""
    inserted = 0
    while True:
        page = lb.get_listens(user, max_ts=max_ts)
        if not page:
            return inserted, True
        for listen in page:
            cur = conn.execute(
                "INSERT OR IGNORE INTO listens "
                "(listened_at, artist_credit, track_name, title_norm, recording_mbid) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    listen.listened_at,
                    listen.artist_credit,
                    listen.track_name,
                    norm_title(listen.track_name),
                    listen.recording_mbid,
                ),
            )
            if cur.rowcount:
                inserted += 1
                conn.executemany(
                    "INSERT INTO listen_artists (listen_id, artist_mbid, name, name_norm) "
                    "VALUES (?, ?, ?, ?)",
                    [(cur.lastrowid, mbid, name, norm_name(name)) for mbid, name in listen.artists],
                )
        conn.commit()
        oldest = min(x.listened_at for x in page)
        if stop_ts is not None and oldest <= stop_ts:
            return inserted, False
        max_ts = oldest


def sync_history(conn: sqlite3.Connection, lb: ListenBrainzClient, user: str) -> int:
    stop_ts = latest_listen_ts(conn)
    inserted, reached_end = _page_back(conn, lb, user, None, stop_ts)
    if reached_end and stop_ts is None:
        kv_set(conn, _BACKFILL_KEY, "1")
    if kv_get(conn, _BACKFILL_KEY) != "1":
        oldest = conn.execute("SELECT MIN(listened_at) FROM listens").fetchone()[0]
        if oldest is not None:
            more, _ = _page_back(conn, lb, user, oldest, None)
            inserted += more
        kv_set(conn, _BACKFILL_KEY, "1")
    return inserted


@dataclass
class KnownSets:
    artist_mbids: set[str]
    artist_names: set[str]  # normalized

    def contains(self, mbid: str | None, name: str) -> bool:
        if mbid is not None and mbid in self.artist_mbids:
            return True
        key = norm_name(name)
        return key != "" and key in self.artist_names


def _name_key(name: str) -> str | None:
    """Normalized name for SQL matching; None (matches nothing) for a blank name."""
    return norm_name(name) or None


def known_artists(conn: sqlite3.Connection) -> KnownSets:
    mbids = {
        r[0] for r in conn.execute("SELECT DISTINCT artist_mbid FROM listen_artists") if r[0]
    }
    names = {r[0] for r in conn.execute("SELECT DISTINCT name_norm FROM listen_artists") if r[0]}
    return KnownSets(mbids, names)


def top_artists(conn: sqlite3.Connection, since_ts: int | None, limit: int) -> list[ArtistCount]:
    rows = conn.execute(
        "SELECT la.listen_id, la.artist_mbid, la.name, la.name_norm FROM listen_artists la "
        "JOIN listens l ON l.id = la.listen_id WHERE (? IS NULL OR l.listened_at >= ?)",
        (since_ts, since_ts),
    )
    listens: dict[str, set[int]] = {}
    names: dict[str, Counter] = {}
    mbids: dict[str, str | None] = {}
    for listen_id, mbid, name, name_norm in rows:
        key = mbid or name_norm
        if not key:
            continue
        listens.setdefault(key, set()).add(listen_id)
        names.setdefault(key, Counter())[name] += 1
        mbids[key] = mbid
    result = [
        ArtistCount(names[k].most_common(1)[0][0], mbids[k], len(ids)) for k, ids in listens.items()
    ]
    result.sort(key=lambda a: (-a.count, a.name))
    return result[:limit]


def played_titles(conn: sqlite3.Connection, artist: ArtistCount, limit: int = 40) -> list[str]:
    rows = conn.execute(
        f"SELECT l.track_name FROM listens l WHERE {_ARTIST_MATCH} "
        "GROUP BY l.track_name ORDER BY COUNT(*) DESC, l.track_name LIMIT ?",
        (artist.mbid, _name_key(artist.name), limit),
    )
    return [r[0] for r in rows]


def played_keys(
    conn: sqlite3.Connection, artist_mbid: str | None, artist_name: str
) -> tuple[set[str], set[str]]:
    rows = conn.execute(
        f"SELECT l.recording_mbid, l.title_norm FROM listens l WHERE {_ARTIST_MATCH}",
        (artist_mbid, _name_key(artist_name)),
    ).fetchall()
    return {r[0] for r in rows if r[0]}, {r[1] for r in rows}


def artist_listen_count(
    conn: sqlite3.Connection,
    artist_mbid: str | None,
    artist_name: str,
    since_ts: int,
    until_ts: int,
) -> int:
    return conn.execute(
        f"SELECT COUNT(*) FROM listens l WHERE {_ARTIST_MATCH} "
        "AND l.listened_at >= ? AND l.listened_at < ?",
        (artist_mbid, _name_key(artist_name), since_ts, until_ts),
    ).fetchone()[0]


def recording_listen_count(
    conn: sqlite3.Connection,
    recording_mbid: str | None,
    artist_name: str,
    title: str,
    since_ts: int,
    until_ts: int,
) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM listens l WHERE l.listened_at >= ? AND l.listened_at < ? "
        "AND ((? IS NOT NULL AND l.recording_mbid = ?) OR (l.title_norm = ? AND "
        "l.id IN (SELECT listen_id FROM listen_artists WHERE name_norm = ?)))",
        (
            since_ts,
            until_ts,
            recording_mbid,
            recording_mbid,
            norm_title(title) or None,
            _name_key(artist_name),
        ),
    ).fetchone()[0]
