"""Run orchestration: sync, learn, generate, publish."""

from __future__ import annotations

import json
import logging
import random
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import httpx

from . import APP_NAME, REPO_URL, __version__
from .db import kv_set
from .history import (
    KnownSets,
    known_artists,
    latest_listen_ts,
    played_keys,
    played_titles,
    sync_history,
    top_artists,
)
from .learning import (
    evaluate_verdicts,
    load_exclusions,
    recent_successes,
    recently_used_seeds,
    success_artists,
    update_observations,
)
from .library import JellyfinLibrary, LibrarySource, in_discoveries
from .listenbrainz import ListenBrainzClient, ListenBrainzUnavailable
from .llm import LLMClient
from .mbcache import MBCache
from .models import Accepted, GenerationStats, LibTrack, Rejection
from .musicbrainz import MusicBrainzClient, MusicBrainzUnavailable
from .normalize import norm_name, norm_title
from .prompting import Profile, Prompts, load_prompts
from .publish import publish_playlist
from .seeds import pick_known_artists, pick_seeds
from .selection import InsufficientTracks, SelectionContext, select
from .settings import Settings

logger = logging.getLogger(__name__)

Status = Literal["success", "failed", "insufficient"]
Trigger = Literal["scheduled", "manual", "eval"]

RECENT_DAYS = 90
RECENT_TOP = 50
ALLTIME_TOP = 150
# Most listened artists, sent only as a hint: validation filters every known artist afterwards,
# and a long hard "do not recommend" list made thinking models loop while checking it.
EXCLUDED_KNOWN = 150
# Seeds and known artists asked for, per playlist place: about 30 % extra to cover rejections.
SEED_RATIO = 1.3
PLAYED_TITLES = 40
LB_DOWN_WARNING = "ListenBrainz unavailable, using local history"
LIBRARY_DOWN_WARNING = "Library unavailable, verdicts postponed"
INTERRUPTED_ERROR = "interrupted (process restarted)"


@dataclass
class Deps:
    conn: sqlite3.Connection
    settings: Settings
    lb: ListenBrainzClient
    mb: MusicBrainzClient
    llm: LLMClient
    library: LibrarySource | None
    prompts: Prompts
    now: Callable[[], datetime]
    rng: random.Random
    http: httpx.Client | None = None
    cache: MBCache | None = None

    def close(self) -> None:
        if self.http is not None:
            self.http.close()


@dataclass
class RunResult:
    run_id: int
    status: Status
    tracks: int
    stats: GenerationStats
    error: str | None
    warnings: list[str]
    playlist_mbid: str | None
    recreated: bool


class _NoHistory(Exception):
    pass


def build_deps(
    conn: sqlite3.Connection,
    settings: Settings,
    prompt_dir: Path | None = None,
    model_override: str | None = None,
) -> Deps:
    http = httpx.Client(timeout=30)
    library = None
    if settings.library_configured():
        library = JellyfinLibrary(
            http,
            str(settings.get("jellyfin_url")),
            str(settings.get("jellyfin_api_key")),
            str(settings.get("jellyfin_user")),
            str(settings.get("discoveries_path")),
        )
    api_key = settings.get("llm_api_key")
    cache = MBCache(conn)
    return Deps(
        conn=conn,
        settings=settings,
        lb=ListenBrainzClient(http, str(settings.get("listenbrainz_token"))),
        mb=MusicBrainzClient(
            http, USER_AGENT, cache=cache
        ),
        llm=LLMClient(
            http,
            str(settings.get("llm_base_url")),
            model_override or str(settings.get("llm_model")),
            api_key=str(api_key) if api_key else None,
            temperature=float(settings.get("llm_temperature")),  # always set: has a default
            stream=bool(settings.get("llm_stream")),
            extra_body=json.loads(str(settings.get("llm_extra_body") or "{}")),
        ),
        library=library,
        prompts=load_prompts(prompt_dir),
        now=lambda: datetime.now(UTC),
        rng=random.Random(),
        http=http,
        cache=cache,
    )


def create_run(conn: sqlite3.Connection, trigger: str, attempt: int, now_ts: int) -> int:
    cur = conn.execute(
        "INSERT INTO runs (trigger, attempt, started_at, status) VALUES (?, ?, ?, 'running')",
        (trigger, attempt, now_ts),
    )
    conn.commit()
    assert cur.lastrowid is not None
    return cur.lastrowid


def fail_stale_runs(conn: sqlite3.Connection, now_ts: int) -> int:
    """Mark runs left 'running' by a previous process as failed; return how many."""
    cur = conn.execute(
        "UPDATE runs SET status = 'failed', error = ?, finished_at = ? WHERE status = 'running'",
        (INTERRUPTED_ERROR, now_ts),
    )
    conn.commit()
    if cur.rowcount:
        logger.warning("Marked %s interrupted run(s) as failed", cur.rowcount)
    return cur.rowcount


USER_AGENT = f"{APP_NAME}/{__version__} ( {REPO_URL} )"
PROGRESS_KEY = "run_progress"  # how far the generation is, for the run page


def _set_stage(conn: sqlite3.Connection, run_id: int, stage: str) -> None:
    conn.execute("UPDATE runs SET stage = ? WHERE id = ?", (stage, run_id))
    conn.commit()


def _stats_json(stats: GenerationStats, final_tracks: int) -> str:
    data = asdict(stats)
    data["rejections"] = dict(stats.rejections)
    llm_accepted = stats.accepted - stats.fallbacks
    data["valid_rate"] = round(100 * llm_accepted / stats.proposals, 1) if stats.proposals else 0.0
    data["final_tracks"] = final_tracks
    return json.dumps(data)


def _sync(deps: Deps, warnings: list[str]) -> None:
    try:
        sync_history(deps.conn, deps.lb, str(deps.settings.get("listenbrainz_user")))
    except ListenBrainzUnavailable as exc:
        logger.warning("%s: %s", LB_DOWN_WARNING, exc)
        warnings.append(LB_DOWN_WARNING)
    if latest_listen_ts(deps.conn) is None:
        raise _NoHistory("no listening history")


def _learn(deps: Deps, now_ts: int, warnings: list[str]) -> list[LibTrack]:
    """Update verdicts; return the library tracks outside the discoveries folder (empty without library)."""
    # History not synced this run: missing listens must not turn into timeout verdicts.
    allow_timeouts = LB_DOWN_WARNING not in warnings
    if deps.library is None:
        evaluate_verdicts(deps.conn, now_ts, library_configured=False, allow_timeouts=allow_timeouts)
        return []
    try:
        tracks = deps.library.tracks()
    except Exception as exc:  # noqa: BLE001 — any library failure keeps verdicts pending
        logger.warning("%s: %s", LIBRARY_DOWN_WARNING, exc)
        warnings.append(LIBRARY_DOWN_WARNING)
        return []
    update_observations(deps.conn, tracks, deps.library.discoveries_path, now_ts)
    evaluate_verdicts(deps.conn, now_ts, library_configured=True, allow_timeouts=allow_timeouts)
    return [t for t in tracks if not in_discoveries(t, deps.library.discoveries_path)]


def _known(conn: sqlite3.Connection, library: list[LibTrack]) -> tuple[KnownSets, set[tuple[str, str]]]:
    known = known_artists(conn)
    for mbid, name in success_artists(conn):
        if mbid:
            known.artist_mbids.add(mbid)
        if key := norm_name(name):
            known.artist_names.add(key)
    library_played: set[tuple[str, str]] = set()
    for track in library:
        title = norm_title(track.title)
        for artist in track.artists:
            if not (key := norm_name(artist)):
                continue
            known.artist_names.add(key)
            if title:
                library_played.add((key, title))
    return known, library_played


def seeds_for(quota_new: int) -> int:
    """Seed artists for a new-artist quota: up to 3 artists each, with ~30 % to spare (40 -> 17)."""
    return round(quota_new * SEED_RATIO / 3)


def _context(deps: Deps, now_ts: int, library: list[LibTrack]) -> SelectionContext:
    conn = deps.conn
    quota_new = int(deps.settings.get("new_tracks"))
    quota_known = int(deps.settings.get("known_tracks"))
    known, library_played = _known(conn, library)
    recent = top_artists(conn, now_ts - RECENT_DAYS * 86400, RECENT_TOP)
    alltime = top_artists(conn, None, ALLTIME_TOP)
    successes = recent_successes(conn)
    exclusions = load_exclusions(conn, now_ts)
    profile = Profile(
        recent_top=recent,
        alltime_top=alltime,
        successes=successes,
        excluded=[a.name for a in top_artists(conn, None, EXCLUDED_KNOWN)],
    )
    seeds = pick_seeds(
        recent, alltime, successes, recently_used_seeds(conn, now_ts), seeds_for(quota_new), deps.rng
    )
    known_list = [
        (a, played_titles(conn, a, PLAYED_TITLES))
        for a in pick_known_artists(recent, round(quota_known * SEED_RATIO), deps.rng)
    ]
    return SelectionContext(
        mb=deps.mb,
        lb=deps.lb,
        llm=deps.llm,
        prompts=deps.prompts,
        profile=profile,
        known=known,
        exclusions=exclusions,
        new_seeds=seeds,
        known_artists=known_list,
        played=lambda artist: played_keys(conn, artist.mbid, artist.name),
        library_played=library_played,
        rng=deps.rng,
        tools_enabled=bool(deps.settings.get("llm_tools")),
        quota_new=quota_new,
        quota_known=quota_known,
    )


def _store_rejections(conn: sqlite3.Connection, run_id: int, rejections: list[tuple[int, Rejection]]) -> None:
    conn.executemany(
        "INSERT INTO rejections (run_id, round, category, seed, artist, titles, reason) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (run_id, rnd, r.category, r.rec.seed, r.rec.artist, json.dumps([t.title for t in r.rec.titles]), r.reason)
            for rnd, r in rejections
        ],
    )
    conn.commit()


def _store_suggestions(conn: sqlite3.Connection, run_id: int, tracks: list[Accepted]) -> None:
    conn.executemany(
        "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, "
        "recording_mbid, reason, confidence, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                run_id,
                a.category,
                a.rec.seed,
                a.track.artist_name,
                a.track.artist_mbid,
                a.track.title,
                a.track.recording_mbid,
                a.rec.reason,
                a.rec.confidence,
                a.source,
            )
            for a in tracks
        ],
    )
    conn.commit()


def _store_seeds(conn: sqlite3.Connection, run_id: int, seeds: list[str], now_ts: int) -> None:
    conn.executemany(
        "INSERT INTO seeds_used (run_id, used_at, name_norm) VALUES (?, ?, ?)",
        [(run_id, now_ts, key) for s in seeds if (key := norm_name(s))],
    )
    conn.commit()


def run_generation(
    deps: Deps,
    trigger: Trigger,
    attempt: int = 1,
    publish: bool = True,
    run_id: int | None = None,
) -> RunResult:
    conn = deps.conn
    now_ts = int(deps.now().timestamp())
    if run_id is None:
        run_id = create_run(conn, trigger, attempt, now_ts)
    result = RunResult(run_id, "failed", 0, GenerationStats(), None, [], None, False)
    try:
        _set_stage(conn, run_id, "sync")
        _sync(deps, result.warnings)

        _set_stage(conn, run_id, "learn")
        library = _learn(deps, now_ts, result.warnings)

        _set_stage(conn, run_id, "generate")
        ctx = _context(deps, now_ts, library)
        ctx.on_progress = lambda **p: kv_set(conn, PROGRESS_KEY, json.dumps({"run_id": run_id, **p}))
        try:
            selection = select(ctx)
        except InsufficientTracks as exc:
            _store_rejections(conn, run_id, exc.rejections)
            logger.warning("Run %s: %s", run_id, exc)
            result.status, result.stats, result.tracks, result.error = "insufficient", exc.stats, exc.count, str(exc)
            return result
        result.stats, result.tracks = selection.stats, len(selection.tracks)
        _store_suggestions(conn, run_id, selection.tracks)
        _store_rejections(conn, run_id, selection.rejections)
        if trigger != "eval":
            _store_seeds(conn, run_id, ctx.new_seeds, now_ts)

        if publish and trigger != "eval":
            _set_stage(conn, run_id, "publish")
            published = publish_playlist(conn, deps.lb, deps.settings, selection.tracks, run_id, deps.now())
            result.playlist_mbid, result.recreated = published.playlist_mbid, published.recreated

        _set_stage(conn, run_id, "done")
        result.status = "success"
    except _NoHistory as exc:
        logger.warning("Run %s failed: %s", run_id, exc)
        result.error = str(exc)
    except Exception as exc:
        conn.rollback()
        logger.exception("Run %s failed", run_id)
        result.error = str(exc)
        # select() attaches what it learned before failing: keep it visible in the UI and eval.
        if hasattr(exc, "selection_stats"):
            result.stats = exc.selection_stats
            _store_rejections(conn, run_id, exc.selection_rejections)
    finally:
        _finish(deps, result)
    return result


def _finish(deps: Deps, result: RunResult) -> None:
    deps.conn.execute(
        "UPDATE runs SET status = ?, finished_at = ?, error = ?, warnings = ?, model = ?, "
        "prompt_version = ?, stats = ? WHERE id = ?",
        (
            result.status,
            int(deps.now().timestamp()),
            result.error,
            json.dumps(result.warnings),
            deps.llm.model,
            deps.prompts.version,
            _stats_json(result.stats, result.tracks),
            result.run_id,
        ),
    )
    deps.conn.commit()


PREFETCH_MAX_CONSECUTIVE_ERRORS = 5


def prefetch(deps: Deps, recent_limit: int = RECENT_TOP) -> dict[str, int]:
    """Warm the MusicBrainz cache for the queries the weekly run makes for known artists."""
    counts = {"synced": 0, "artists": 0, "errors": 0, "purged": 0}
    try:
        try:
            counts["synced"] = sync_history(
                deps.conn, deps.lb, str(deps.settings.get("listenbrainz_user"))
            )
        except ListenBrainzUnavailable as exc:
            logger.warning("%s: %s", LB_DOWN_WARNING, exc)
        if deps.cache is not None:
            counts["purged"] = deps.cache.purge_expired()
        since = int(deps.now().timestamp()) - RECENT_DAYS * 86400
        consecutive = 0
        for artist in top_artists(deps.conn, since_ts=since, limit=recent_limit):
            try:
                deps.mb.search_artists(artist.name)
                if artist.mbid:
                    deps.mb.browse_recordings(artist.mbid)
            except MusicBrainzUnavailable as exc:
                counts["errors"] += 1
                consecutive += 1
                logger.warning("Prefetch failed for %s: %s", artist.name, exc)
                if consecutive >= PREFETCH_MAX_CONSECUTIVE_ERRORS:
                    logger.warning("Prefetch stopped: MusicBrainz keeps failing")
                    break
            else:
                counts["artists"] += 1
                consecutive = 0
    except Exception:
        logger.exception("Prefetch crashed")
    return counts
