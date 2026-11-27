"""Local cache of MusicBrainz answers (the public server is slow, busy and rate limited)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from typing import Any

DEFAULT_TTL = 30 * 86400


class MBCache:
    def __init__(
        self,
        conn: sqlite3.Connection,
        ttl_seconds: int = DEFAULT_TTL,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._conn = conn
        self._ttl = ttl_seconds
        self._now = now
        self._lock = threading.Lock()  # the connection is shared between threads

    def get(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT body FROM mb_cache WHERE key = ? AND fetched_at >= ?",
                (key, int(self._now()) - self._ttl),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, key: str, data: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO mb_cache (key, fetched_at, body) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET fetched_at = excluded.fetched_at, body = excluded.body",
                (key, int(self._now()), json.dumps(data)),
            )
            self._conn.commit()

    def purge_expired(self) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM mb_cache WHERE fetched_at < ?", (int(self._now()) - self._ttl,)
            )
            self._conn.commit()
            return cur.rowcount
