"""SQLite connection, schema migration and key-value helpers."""

from __future__ import annotations

import sqlite3
from importlib.resources import files
from pathlib import Path

from .normalize import norm_name, norm_title

SCHEMA_VERSION = 2


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # no-op for :memory:
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    schema = files("scout").joinpath("schema.sql").read_text(encoding="utf-8")
    conn.executescript(schema)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version < 1:
        _renormalize(conn)
    if version < 2:
        # v2: Scout downloads the tracks itself; Explo's settings are gone.
        conn.execute("UPDATE OR IGNORE settings SET key = 'discoveries_path' WHERE key = 'jellyfin_explo_path'")
        conn.execute("DELETE FROM settings WHERE key IN ('jellyfin_explo_path', 'explo_fetch_day', 'explo_fetch_time')")
    if version < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def _renormalize(conn: sqlite3.Connection) -> None:
    """v1: names and titles keep non-Latin letters; recompute every stored normalized value."""
    conn.executemany(
        "UPDATE listens SET title_norm = ? WHERE id = ?",
        [(norm_title(r[1]), r[0]) for r in conn.execute("SELECT id, track_name FROM listens")],
    )
    conn.executemany(
        "UPDATE listen_artists SET name_norm = ? WHERE rowid = ?",
        [(norm_name(r[1]), r[0]) for r in conn.execute("SELECT rowid, name FROM listen_artists")],
    )
    # Only the normalized seed name is stored: re-apply the new rules to it, and drop the
    # values the old ASCII-only rules reduced to "" (their raw name is lost).
    conn.executemany(
        "UPDATE seeds_used SET name_norm = ? WHERE rowid = ?",
        [(norm_name(r[1]), r[0]) for r in conn.execute("SELECT rowid, name_norm FROM seeds_used")],
    )
    conn.execute("DELETE FROM seeds_used WHERE name_norm = ''")


def kv_get(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()
