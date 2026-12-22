"""Command line: serve | run | prefetch | eval | reset."""

from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import time
from pathlib import Path

import uvicorn

from . import APP_NAME
from .db import connect, migrate
from .pipeline import RunResult, build_deps, fail_stale_runs, prefetch, run_generation
from .reset import reset_recommendations
from .scheduler import Runner, build_scheduler
from .settings import Settings
from .web.app import create_app

logger = logging.getLogger(__name__)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=APP_NAME)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="start the web interface and the scheduler")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8080)
    sub.add_parser("run", help="generate and publish the playlist now")
    sub.add_parser("prefetch", help="refresh the MusicBrainz cache for your recent artists")
    ev = sub.add_parser("eval", help="generate without publishing and print quality rates")
    ev.add_argument("--model", help="LLM model to use instead of the configured one")
    ev.add_argument("--prompts", type=Path, help="prompt template directory to use")
    reset = sub.add_parser(
        "reset", help="forget every recommendation (keeps settings, listening history and playlist)"
    )
    reset.add_argument("--yes", action="store_true", help="really delete them")
    return parser


def _print_report(result: RunResult, duration_s: float) -> None:
    s = result.stats
    llm_accepted = s.accepted - s.fallbacks
    valid_rate = round(100 * llm_accepted / s.proposals, 1) if s.proposals else 0.0
    rejections = ", ".join(f"{k}={v}" for k, v in sorted(s.rejections.items())) or "none"
    lines = [
        ("proposals", s.proposals),
        ("accepted", s.accepted),
        ("valid_rate", valid_rate),
        ("rejections", rejections),
        ("fallbacks", s.fallbacks),
        ("llm_calls", s.llm_calls),
        ("llm_failed", s.llm_failed),
        ("tool_calls", s.tool_calls),
        ("rounds", s.rounds),
        ("mb_unavailable", s.mb_unavailable),
        ("lb_matched", s.lb_matched),
        ("final_tracks", result.tracks),
        ("status", result.status),
        ("duration_s", round(duration_s, 1)),
    ]
    for key, value in lines:
        print(f"{key}: {value}")


def _serve(conn: sqlite3.Connection, host: str, port: int) -> int:
    def load() -> Settings:
        return Settings.load(conn, os.environ)

    runner = Runner(deps_factory=lambda: build_deps(conn, load()), settings_loader=load)
    # Started even before setup: an unconfigured scheduled attempt fails and notifies.
    scheduler = build_scheduler(runner, load())
    scheduler.start()
    if "JELLYFIN_EXPLO_PATH" in os.environ and "DISCOVERIES_PATH" not in os.environ:
        logger.warning("JELLYFIN_EXPLO_PATH is no longer read: rename it DISCOVERIES_PATH")
    runner.resume_downloads()
    runner.complete_tags()
    try:
        uvicorn.run(create_app(conn, runner, os.environ, scheduler=scheduler), host=host, port=port)
    finally:
        scheduler.shutdown(wait=False)
    return 0


def _reset(conn: sqlite3.Connection, confirmed: bool) -> int:
    if not confirmed:
        print(
            "This deletes every run, suggestion, verdict and exclusion. Settings, listening history "
            "and the playlist are kept. Run again with --yes to do it."
        )
        return 1
    # Checked before stale runs are cleared: the server may be generating right now.
    if conn.execute("SELECT 1 FROM runs WHERE status = 'running'").fetchone():
        print("A run is in progress: wait for it to finish (or restart Scout), then try again.")
        return 1
    for key, value in reset_recommendations(conn).items():
        print(f"{key}: {value}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(data_dir / "app.db")
    migrate(conn)
    if args.command == "reset":
        return _reset(conn, args.yes)
    # Any run still 'running' belongs to a process that no longer exists.
    fail_stale_runs(conn, int(time.time()))
    if args.command == "serve":
        return _serve(conn, args.host, args.port)

    settings = Settings.load(conn, os.environ)
    if not settings.is_configured():
        raise SystemExit(
            "not configured: set LISTENBRAINZ_USER, LISTENBRAINZ_TOKEN, LLM_BASE_URL and LLM_MODEL "
            "(environment or web setup) first"
        )

    if args.command == "prefetch":
        deps = build_deps(conn, settings)
        try:
            counts = prefetch(deps)
        finally:
            deps.close()
        for key, value in counts.items():
            print(f"{key}: {value}")
        return 0

    is_eval = args.command == "eval"
    deps = build_deps(
        conn,
        settings,
        prompt_dir=args.prompts if is_eval else None,
        model_override=args.model if is_eval else None,
    )
    started = time.monotonic()
    try:
        result = run_generation(deps, "eval" if is_eval else "manual", publish=not is_eval)
    finally:
        deps.close()
    _print_report(result, time.monotonic() - started)
    return 0 if result.status == "success" else 1
