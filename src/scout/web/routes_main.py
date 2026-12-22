"""History, week detail and manual runs with live status."""

from __future__ import annotations

import time
from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from .. import downloads
from ..i18n import t
from ..scheduler import next_weekly_run
from ..settings import Settings
from . import load_settings, queries, render, templates
from .auth import CsrfForm

router = APIRouter()

STAGES = ("sync", "learn", "generate", "publish")
QUEUE_GRACE_S = 60  # a run that just finished: its downloads are about to be queued


def _tz(request: Request) -> str:
    return str(load_settings(request).get("timezone"))


def stage_states(status: str, stage: str | None) -> list[tuple[str, str]]:
    """(stage, state) pairs; state is done, current, failed or pending."""
    current = STAGES.index(stage) if stage in STAGES else len(STAGES) if stage == "done" else -1
    states = []
    for i, name in enumerate(STAGES):
        if status == "success" or i < current:
            state = "done"
        elif i == current:
            state = "current" if status == "running" else "failed"
        else:
            state = "pending"
        states.append((name, state))
    return states


def _next_run(settings: Settings) -> str:
    tz = queries.zone(str(settings.get("timezone")))
    when = next_weekly_run(settings, datetime.now(tz))
    if when is None:
        return ""
    return f"{t('weekday.' + str(when.weekday()))} {when.strftime(queries.TIME_FORMAT)}"


@router.get("/")
def history(request: Request, evals: bool = False) -> Response:
    settings = load_settings(request)
    tz = str(settings.get("timezone"))
    conn = request.app.state.conn
    weeks = queries.list_weeks(conn, tz)
    runs = queries.recent_runs(conn, include_evals=evals)
    return render(
        request,
        "history.html",
        weeks=weeks,
        published=[queries.format_time(w.published_at, tz) for w in weeks],
        runs=runs,
        started=[queries.format_time(r.started_at, tz) for r in runs],
        next_run=_next_run(settings),
        show_evals=evals,
        eval_count=queries.eval_count(conn),
    )


@router.post("/run")
def run_now(request: Request, form: CsrfForm) -> Response:
    run_id = request.app.state.runner.run_manual()
    if run_id is None:
        request.session["flash"] = t("run.busy")
        return RedirectResponse("/", status_code=303)
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


def _can_retry(request: Request, settings: Settings, tracks: list[queries.SuggestionRow]) -> bool:
    """Missing tracks still waiting for a verdict, and no download pass running."""
    runner = request.app.state.runner
    return (
        settings.slskd_configured()
        and runner is not None
        and not runner.downloads_running()
        and not any(tr.download_status in ("pending", "downloading") for tr in tracks)
        and any(tr.download_status == "missing" and tr.verdict == "pending" for tr in tracks)
    )


@router.post("/runs/{run_id}/retry-downloads")
def retry_downloads(request: Request, run_id: int, form: CsrfForm) -> Response:
    runner = request.app.state.runner
    count = runner.retry_downloads(run_id) if runner is not None else None
    if count is None:
        request.session["flash"] = t("download.retry_busy")
    elif count:
        request.session["flash"] = t("download.retry_started_one" if count == 1 else "download.retry_started", count=count)
    else:
        request.session["flash"] = t("download.retry_none")
    return RedirectResponse(f"/runs/{run_id}/tracks", status_code=303)


@router.get("/runs/{run_id}/tracks")
def week(request: Request, run_id: int) -> Response:
    conn = request.app.state.conn
    tz = _tz(request)
    label = queries.run_week(conn, run_id, tz)
    if label is None:
        raise HTTPException(status_code=404)
    stats = queries.run_stats(conn, run_id)
    published = conn.execute(
        "SELECT MIN(published_at) AS p FROM suggestions WHERE run_id = ?", (run_id,)
    ).fetchone()["p"]
    tracks = queries.week_detail(conn, run_id, tz)
    settings = load_settings(request)
    return render(
        request,
        "week.html",
        run_id=run_id,
        week=label,
        published_at=queries.format_time(published, tz),
        sections=[(c, [tr for tr in tracks if tr.category == c]) for c in ("new", "known")],
        tracks=tracks,
        library=settings.library_configured(),
        can_retry=_can_retry(request, settings, tracks),
        rejections=queries.rejection_counts(conn, run_id),
        valid_rate=stats.get("valid_rate"),
    )


def _status_context(request: Request, run_id: int) -> dict[str, object]:
    conn = request.app.state.conn
    status = queries.run_status(conn, run_id)
    if status is None:
        raise HTTPException(status_code=404)
    now = int(time.time())
    running, finished = status["status"] == "running", status["finished_at"]
    stages = stage_states(status["status"], status["stage"])
    counts = downloads.summary(conn, run_id)
    left = counts.get("pending", 0) + counts.get("downloading", 0)
    expected = status["trigger"] != "eval" and load_settings(request).slskd_configured()
    about_to_start = (
        expected and not counts and status["status"] == "success" and now - (finished or 0) < QUEUE_GRACE_S
    )
    downloading = bool(left) or about_to_start
    if counts or about_to_start:
        stages.append(("download", "current" if downloading else "done"))
    elif expected and running:
        stages.append(("download", "pending"))
    return {
        "run_id": run_id,
        "run": status,
        "stages": stages,
        "progress": queries.run_progress(conn, run_id) if running and status["stage"] == "generate" else None,
        "downloads": {"done": counts.get("done", 0), "missing": counts.get("missing", 0), "left": left} if counts else None,
        "downloading": downloading,
        "live": running or downloading,
        "minutes": max(0, (now if running else finished or now) - status["started_at"]) // 60,
    }


@router.get("/runs/{run_id}")
def run_page(request: Request, run_id: int) -> Response:
    return render(request, "run.html", **_status_context(request, run_id))


@router.get("/runs/{run_id}/status")
def run_status(request: Request, run_id: int) -> Response:
    context = _status_context(request, run_id)
    return templates.TemplateResponse(request, "_run_status.html", context)
