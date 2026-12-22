"""Read-only queries behind the history, week detail and run status pages."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..db import kv_get
from ..learning import VERDICT_WINDOW
from ..pipeline import PROGRESS_KEY

TIME_FORMAT = "%Y-%m-%d %H:%M"
RECENT_RUNS = 20


@dataclass(frozen=True)
class WeekSummary:
    week: str
    run_id: int
    published_at: int
    tracks: int
    successes: int
    failures: int
    pending: int
    void: int
    success_rate: float | None


@dataclass(frozen=True)
class RunSummary:
    run_id: int
    trigger: str
    status: str
    started_at: int
    valid_rate: float | None  # None when the run got no proposal
    has_details: bool  # has suggestions or rejections to show


@dataclass(frozen=True)
class SuggestionRow:
    artist_name: str
    title: str
    category: str
    seed: str
    reason: str
    confidence: str
    source: str
    verdict: str
    verdict_signal: str | None
    liked: bool
    recording_mbid: str
    published_at: int | None
    seen: bool  # observed in the library (discoveries folder, favorites or downloaded)
    verdict_due: str | None  # date of the verdict for a published, pending track
    download_status: str | None = None  # pending|downloading|done|missing, None if never queued
    download_error: str | None = None


def zone(tz: str) -> tzinfo:
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        return UTC


def format_time(ts: int | None, tz: str) -> str:
    if ts is None:
        return ""
    return datetime.fromtimestamp(ts, zone(tz)).strftime(TIME_FORMAT)


def iso_week(ts: int, tz: str) -> str:
    year, week, _ = datetime.fromtimestamp(ts, zone(tz)).isocalendar()
    return f"{year}-W{week:02d}"


def list_weeks(conn: sqlite3.Connection, tz: str) -> list[WeekSummary]:
    """One entry per run that published at least one suggestion, latest first."""
    rows = conn.execute(
        "SELECT run_id, MIN(published_at) AS published_at, COUNT(*) AS tracks, "
        "SUM(verdict = 'success') AS successes, SUM(verdict = 'failure') AS failures, "
        "SUM(verdict = 'pending') AS pending, SUM(verdict = 'void') AS void "
        "FROM suggestions GROUP BY run_id HAVING MIN(published_at) IS NOT NULL "
        "ORDER BY published_at DESC, run_id DESC"
    ).fetchall()
    weeks = []
    for r in rows:
        decided = r["successes"] + r["failures"]
        weeks.append(
            WeekSummary(
                week=iso_week(r["published_at"], tz),
                run_id=r["run_id"],
                published_at=r["published_at"],
                tracks=r["tracks"],
                successes=r["successes"],
                failures=r["failures"],
                pending=r["pending"],
                void=r["void"],
                success_rate=r["successes"] / decided if decided else None,
            )
        )
    return weeks


def recent_runs(
    conn: sqlite3.Connection, limit: int = RECENT_RUNS, include_evals: bool = False
) -> list[RunSummary]:
    """The latest runs of any status, latest first; evaluations only when asked."""
    rows = conn.execute(
        "SELECT r.id, r.trigger, r.status, r.started_at, r.stats, "
        "EXISTS (SELECT 1 FROM suggestions WHERE run_id = r.id) "
        "OR EXISTS (SELECT 1 FROM rejections WHERE run_id = r.id) AS has_details "
        "FROM runs r WHERE ? OR r.trigger != 'eval' ORDER BY r.started_at DESC, r.id DESC LIMIT ?",
        (include_evals, limit),
    ).fetchall()
    runs = []
    for r in rows:
        stats = _json(r["stats"], {})
        rate = stats.get("valid_rate") if stats.get("proposals") else None
        runs.append(
            RunSummary(
                run_id=r["id"],
                trigger=r["trigger"],
                status=r["status"],
                started_at=r["started_at"],
                valid_rate=float(rate) if isinstance(rate, int | float) else None,
                has_details=bool(r["has_details"]),
            )
        )
    return runs


def run_week(conn: sqlite3.Connection, run_id: int, tz: str) -> str | None:
    """ISO week of a run: its publication, else its start. None for an unknown run."""
    row = conn.execute(
        "SELECT COALESCE((SELECT MIN(published_at) FROM suggestions WHERE run_id = r.id), r.started_at) AS ts "
        "FROM runs r WHERE r.id = ?",
        (run_id,),
    ).fetchone()
    return iso_week(row["ts"], tz) if row else None


def week_detail(conn: sqlite3.Connection, run_id: int, tz: str = "UTC") -> list[SuggestionRow]:
    rows = conn.execute(
        "SELECT s.*, d.status AS download_status, d.error AS download_error FROM suggestions s "
        "LEFT JOIN downloads d ON d.suggestion_id = s.id WHERE s.run_id = ? ORDER BY s.id",
        (run_id,),
    ).fetchall()
    return [
        SuggestionRow(
            artist_name=r["artist_name"],
            title=r["title"],
            category=r["category"],
            seed=r["seed"],
            reason=r["reason"],
            confidence=r["confidence"],
            source=r["source"],
            verdict=r["verdict"],
            verdict_signal=r["verdict_signal"],
            liked=r["liked_at"] is not None,
            recording_mbid=r["recording_mbid"],
            published_at=r["published_at"],
            seen=r["seen_at"] is not None,
            verdict_due=(
                format_time(r["published_at"] + VERDICT_WINDOW, tz)[:10] if r["published_at"] else None
            ),
            download_status=r["download_status"],
            download_error=r["download_error"],
        )
        for r in rows
    ]


def rejection_counts(conn: sqlite3.Connection, run_id: int) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT reason, COUNT(*) AS n FROM rejections WHERE run_id = ? GROUP BY reason ORDER BY n DESC, reason",
        (run_id,),
    ).fetchall()
    return [(r["reason"], r["n"]) for r in rows]


def _json(text: str | None, default: Any) -> Any:
    try:
        value = json.loads(text or "")
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def run_stats(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT stats FROM runs WHERE id = ?", (run_id,)).fetchone()
    return _json(row["stats"], {}) if row else {}


def run_status(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    """Live state of a run, or None when the id is unknown."""
    row = conn.execute(
        "SELECT status, stage, error, warnings, stats, trigger, started_at, finished_at FROM runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "status": row["status"],
        "stage": row["stage"],
        "trigger": row["trigger"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "error": row["error"],
        "warnings": _json(row["warnings"], []),
        "stats": _json(row["stats"], {}),
    }


def run_progress(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    """How far the generation of this run is, or None before its first step."""
    progress = _json(kv_get(conn, PROGRESS_KEY), {})
    return progress if progress.get("run_id") == run_id else None


def eval_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM runs WHERE trigger = 'eval'").fetchone()[0]
