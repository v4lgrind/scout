"""Command line: serve | run | eval."""

from __future__ import annotations

import argparse
import logging
import os
import time
from pathlib import Path

from . import APP_NAME
from .db import connect, migrate
from .pipeline import RunResult, build_deps, run_generation
from .settings import Settings

logger = logging.getLogger(__name__)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=APP_NAME)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="start the web interface and the scheduler")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8080)
    sub.add_parser("run", help="generate and publish the playlist now")
    ev = sub.add_parser("eval", help="generate without publishing and print quality rates")
    ev.add_argument("--model", help="LLM model to use instead of the configured one")
    ev.add_argument("--prompts", type=Path, help="prompt template directory to use")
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
        ("rounds", s.rounds),
        ("final_tracks", result.tracks),
        ("status", result.status),
        ("duration_s", round(duration_s, 1)),
    ]
    for key, value in lines:
        print(f"{key}: {value}")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.command == "serve":
        print("serve is wired in a later task")
        return 2

    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = connect(data_dir / "app.db")
    migrate(conn)
    settings = Settings.load(conn, os.environ)
    if not settings.is_configured():
        raise SystemExit(
            "not configured: set LISTENBRAINZ_USER, LISTENBRAINZ_TOKEN, LLM_BASE_URL and LLM_MODEL "
            "(environment or web setup) first"
        )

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
