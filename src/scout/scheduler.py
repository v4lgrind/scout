"""Weekly schedule, hourly retries and the single-run lock."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TypeVar
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from . import download_job, downloads, housekeeping, notify
from .pipeline import Deps, RunResult, create_run, prefetch, run_generation
from .reset import reset_recommendations
from .settings import Settings

logger = logging.getLogger(__name__)
T = TypeVar("T")

WEEKLY_JOB = "weekly"
NIGHTLY_JOB = "nightly"
HOUSEKEEPING_JOB = "housekeeping"
NIGHT_DOWNLOADS_JOB = "night-downloads"
RETRY_PASS = 3  # pass number of the Retry button: the night pass only retries pass 1
# A late scheduler (sleeping host, slow start) still runs the job, once, within 6 hours.
JOB_OPTIONS = {"misfire_grace_time": 6 * 3600, "coalesce": True}
PLAYLIST_URL = "https://listenbrainz.org/playlist/"

Notifier = Callable[[Settings, notify.Notification], bool]
DownloadJob = Callable[..., download_job.JobResult]


def _in_thread(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True).start()


class Runner:
    def __init__(
        self,
        deps_factory: Callable[[], Deps],
        settings_loader: Callable[[], Settings],
        notifier: Notifier = notify.send,
        schedule_retry: Callable[[datetime, int], None] | None = None,
        now: Callable[[], datetime] | None = None,
        download: DownloadJob = download_job.run,
        spawn: Callable[[Callable[[], None]], None] = _in_thread,
    ) -> None:
        self._deps_factory = deps_factory
        self._settings_loader = settings_loader
        self._notifier = notifier
        self.schedule_retry = schedule_retry or self._no_scheduler
        # The one place allowed to read the clock.
        self.now = now or (lambda: datetime.now(ZoneInfo(str(settings_loader().get("timezone")))))
        self.lock = threading.Lock()
        # Downloads take up to 2 h a pass: their own lock, so runs and housekeeping are not blocked.
        self.download_lock = threading.Lock()
        self._download = download
        self._spawn = spawn
        self._thread: threading.Thread | None = None

    @staticmethod
    def _no_scheduler(when: datetime, attempt: int) -> None:
        logger.error("No scheduler attached: retry %s not scheduled", attempt)

    def attach(self, scheduler: BackgroundScheduler) -> None:
        """Schedule retries as one-off jobs on this scheduler (unless a custom one was given)."""

        def schedule(when: datetime, attempt: int) -> None:
            scheduler.add_job(
                self.scheduled_attempt,
                DateTrigger(run_date=when),
                args=[attempt],
                id=f"retry-{attempt}",
                replace_existing=True,
                **JOB_OPTIONS,
            )

        self.schedule_retry = schedule

    def is_running(self) -> bool:
        return self.lock.locked()

    def exclusive(self, fn: Callable[[], T]) -> T | None:
        """Call ``fn`` while holding the run lock; return None without calling it if a run is in progress."""
        if not self.lock.acquire(blocking=False):
            return None
        try:
            return fn()
        finally:
            self.lock.release()

    def run_manual(self) -> int | None:
        if not self.lock.acquire(blocking=False):
            return None
        deps: Deps | None = None
        try:
            deps = self._deps_factory()
            run_id = create_run(deps.conn, "manual", 1, int(self.now().timestamp()))
            thread = threading.Thread(target=self._manual_worker, args=(deps, run_id), daemon=True)
            self._thread = thread
            thread.start()
        except Exception:
            logger.exception("Could not start manual run")
            if deps is not None:
                self._close(deps)
            self.lock.release()
            raise
        return run_id

    def _manual_worker(self, deps: Deps, run_id: int) -> None:
        result = None
        try:
            result = run_generation(deps, "manual", run_id=run_id)
        except Exception:
            logger.exception("Manual run %s crashed", run_id)
        finally:
            self._close(deps)
            self.lock.release()
        if result is not None and result.status == "success":
            self.start_download(result.run_id, notify_url=None)

    @staticmethod
    def _close(deps: Deps) -> None:
        try:
            deps.close()
        except Exception:
            logger.exception("Closing run dependencies failed")

    def scheduled_attempt(self, attempt: int = 1) -> RunResult | None:
        result: RunResult | None = None
        error = "Another run is already in progress"
        if self.lock.acquire(blocking=False):
            try:
                deps = self._deps_factory()
                try:
                    result = run_generation(deps, "scheduled", attempt)
                finally:
                    self._close(deps)
            except Exception as exc:
                logger.exception("Scheduled attempt %s crashed", attempt)
                error = str(exc) or type(exc).__name__
            finally:
                self.lock.release()
        else:
            logger.warning("Scheduled attempt %s skipped: a run is in progress", attempt)
        try:
            self._after_attempt(result, error, attempt)
        except Exception:
            logger.exception("Post-run handling failed")
        return result

    def prefetch(self) -> dict[str, int] | None:
        """Warm the MusicBrainz cache; skipped while a run is in progress. Never raises."""
        if not self.lock.acquire(blocking=False):
            logger.warning("Nightly prefetch skipped: a run is in progress")
            return None
        try:
            deps = self._deps_factory()
            try:
                counts = prefetch(deps)
            finally:
                self._close(deps)
            logger.info("Nightly prefetch done: %s", counts)
            return counts
        except Exception:
            logger.exception("Nightly prefetch crashed")
            return None
        finally:
            self.lock.release()

    def housekeeping(self) -> housekeeping.Report | None:
        """Nightly housekeeping of the discoveries folder; skipped when off or busy. Never raises."""
        settings = self._settings_loader()
        if settings.get("housekeeping_mode") == "off":
            return None
        # Waits for a download pass: pruning could remove a folder a file is being copied into.
        with self.download_lock:
            return self._housekeeping(settings)

    def _housekeeping(self, settings: Settings) -> housekeeping.Report | None:
        if not self.lock.acquire(blocking=False):
            logger.warning("Housekeeping skipped: a run is in progress")
            return None
        report = None
        try:
            deps = self._deps_factory()
            try:
                report = housekeeping.run_configured(
                    deps.conn, settings, deps.library, self.now().timestamp()  # type: ignore[arg-type]
                )
            finally:
                self._close(deps)
        except Exception:
            logger.exception("Housekeeping crashed")
        finally:
            self.lock.release()
        if report is not None and report.errors:
            shown = "\n".join(report.errors[:10])
            self._notify(settings, notify.Notification("housekeeping_error", "Discoveries housekeeping had errors", shown))
        return report

    def start_housekeeping(self) -> bool:
        """Run housekeeping now in the background; False if a run is in progress."""
        if self.is_running():
            return False
        thread = threading.Thread(target=self.housekeeping, daemon=True)
        self._thread = thread
        thread.start()
        return True

    def start_download(self, run_id: int, notify_url: str | None) -> bool:
        """Queue a published run's tracks and download them in the background (pass 1).
        ``notify_url``: the playlist to point to in the notification, None for no notification."""
        if not self._settings_loader().slskd_configured():
            return False
        try:
            deps = self._deps_factory()
            try:
                # Queued now: a pass already running is waited for, the tracks are never lost.
                downloads.queue(deps.conn, run_id, int(self.now().timestamp()))
            finally:
                self._close(deps)
        except Exception:
            logger.exception("Could not queue the downloads of run %s", run_id)
            return False
        year, week, _ = self.now().isocalendar()
        iso_week = f"{year}-W{week:02d}"
        self._spawn(lambda: self._download_pass(run_id, 1, notify_url, iso_week))
        return True

    def resume_downloads(self) -> bool:
        """After a restart, finish the pass that was interrupted. Never raises."""
        try:
            if not self._settings_loader().slskd_configured():
                return False
            deps = self._deps_factory()
            try:
                interrupted = download_job.resumable(deps)
                # Runs queued behind the interrupted pass were waiting for the lock: resume them too.
                waiting = downloads.unfinished_passes(deps.conn)
            finally:
                self._close(deps)
        except Exception:
            logger.exception("Could not check for an interrupted download pass")
            return False
        passes = ([interrupted] if interrupted else []) + [
            p for p in waiting if not interrupted or p[0] != interrupted[0]
        ]
        for run_id, pass_no in passes:
            self._spawn(lambda run_id=run_id, pass_no=pass_no: self._download_pass(run_id, pass_no))
        return bool(passes)

    def complete_tags(self) -> None:
        """In the background: finish the tags of files an older version downloaded. Never raises."""

        def work() -> None:
            with self.download_lock:
                try:
                    deps = self._deps_factory()
                    try:
                        count = download_job.complete_tags(deps)
                    finally:
                        self._close(deps)
                    if count:
                        logger.info("Completed the tags of %d downloaded files", count)
                except Exception:
                    logger.warning("Could not complete the tags of older downloads", exc_info=True)

        self._spawn(work)

    def _download_pass(
        self, run_id: int, pass_no: int, notify_url: str | None = None, iso_week: str | None = None
    ) -> None:
        with self.download_lock:  # one pass at a time: wait for the one running
            try:
                deps = self._deps_factory()
                try:
                    result = self._run_pass(deps, run_id, pass_no)
                finally:
                    self._close(deps)
            except Exception:
                logger.exception("Download pass %s of run %s failed", pass_no, run_id)
                return
        logger.info("Download pass %s of run %s: %s", pass_no, run_id, result)
        if notify_url is not None:
            self._notify_downloads(result, notify_url, iso_week)

    def _run_pass(self, deps: Deps, run_id: int, pass_no: int) -> download_job.JobResult:
        """One pass; if it crashes, its tracks become missing so the night pass retries them."""
        try:
            # The Jellyfin playlist only shows the latest run.
            return self._download(deps, run_id, pass_no, update_playlist=run_id == downloads.latest_run(deps.conn))
        except Exception as exc:
            downloads.give_up(deps.conn, run_id, f"download pass failed: {exc}", int(self.now().timestamp()))
            raise

    def _notify_downloads(self, result: download_job.JobResult, url: str, iso_week: str | None) -> None:
        settings = self._settings_loader()
        if not settings.get("notify_on_success"):
            return
        if result.in_jellyfin is None:
            message = f"{result.done}/{result.total} tracks downloaded: {url}"
        else:
            message = f"{result.in_jellyfin}/{result.total} tracks in Jellyfin: {url}"
        self._notify(settings, notify.Notification(
            "downloads_done", "Discovery playlist ready", message, url, result.done, iso_week,
        ))

    def downloads_running(self) -> bool:
        return self.download_lock.locked()

    def retry_downloads(self, run_id: int) -> int | None:
        """Retry button: queue the run's missing tracks again and download them; how many.
        None when it cannot now: slskd not set up, or a pass running (it would reuse its old
        search results instead of searching again)."""
        if not self._settings_loader().slskd_configured() or self.downloads_running():
            return None
        try:
            deps = self._deps_factory()
            try:
                count = downloads.retry_missing(deps.conn, run_id, RETRY_PASS, int(self.now().timestamp()))
            finally:
                self._close(deps)
        except Exception:
            logger.exception("Could not queue the missing tracks of run %s again", run_id)
            return None
        if count:
            self._spawn(lambda: self._download_pass(run_id, RETRY_PASS))
        return count

    def night_downloads(self) -> None:
        """Second pass: retry the tracks the first pass missed, silently. Never raises."""
        if not self._settings_loader().slskd_configured():
            return
        with self.download_lock:
            try:
                deps = self._deps_factory()
                try:
                    runs = downloads.runs_with_missing(deps.conn, pass_no=1)
                    for run_id in runs:
                        downloads.retry_missing(deps.conn, run_id, 2, int(self.now().timestamp()))
                    # The latest run goes through too, even complete: Jellyfin may have indexed
                    # some files too late for yesterday's playlist.
                    latest = downloads.latest_run(deps.conn)
                    for run_id in runs + ([latest] if latest is not None and latest not in runs else []):
                        try:
                            self._run_pass(deps, run_id, 2)
                        except Exception:
                            logger.exception("Night download pass of run %s failed", run_id)
                finally:
                    self._close(deps)
            except Exception:
                logger.exception("Night download pass crashed")

    def reset(self, delete_files: bool) -> dict[str, object] | None:
        """Start over: optionally delete downloads (not favorites), then forget recommendations.
        None if a run or a download pass is in progress."""

        def work() -> dict[str, object] | None:
            if not self.download_lock.acquire(blocking=False):
                return None  # the pass would keep filing tracks into a wiped folder
            try:
                deps = self._deps_factory()
                try:
                    files = None
                    if delete_files:
                        if deps.library is None:
                            files = housekeeping.Report(mode="wipe", errors=["Jellyfin is not configured"])
                        else:
                            files = housekeeping.wipe(
                                deps.conn,
                                deps.library,  # type: ignore[arg-type]
                                housekeeping.configured_root(deps.settings),
                                self.now().timestamp(),
                            )
                    return {"counts": reset_recommendations(deps.conn), "files": files}
                finally:
                    self._close(deps)
            finally:
                self.download_lock.release()

        return self.exclusive(work)

    def _after_attempt(self, result: RunResult | None, error: str, attempt: int) -> None:
        settings = self._settings_loader()
        year, week, _ = self.now().isocalendar()
        iso_week = f"{year}-W{week:02d}"
        if result is not None and result.status == "success":
            url = f"{PLAYLIST_URL}{result.playlist_mbid}"
            downloading = self.start_download(result.run_id, notify_url=url)
            if result.recreated and not (downloading and settings.get("notify_on_success")):
                # Otherwise the download notification carries the new link.
                self._notify(settings, notify.Notification(
                    "playlist_recreated", "Discovery playlist recreated",
                    f"The old one was deleted on ListenBrainz: {url}", url, result.tracks, iso_week,
                ))
            elif settings.get("notify_on_success") and not downloading:  # the download notifies
                self._notify(settings, notify.Notification(
                    "playlist_published", "Discovery playlist ready",
                    f"{result.tracks} tracks published: {url}", url, result.tracks, iso_week,
                ))
            return
        if result is not None:
            error = result.error or result.status
        if attempt <= int(settings.get("retry_count") or 0):
            interval = timedelta(minutes=int(settings.get("retry_interval_minutes") or 0))
            self.schedule_retry(self.now() + interval, attempt + 1)
        else:
            self._notify(settings, notify.Notification(
                "run_failed", "Discovery playlist not generated",
                f"{error}\nLast week's playlist was kept.", week=iso_week,
            ))

    def _notify(self, settings: Settings, n: notify.Notification) -> None:
        try:
            self._notifier(settings, n)
        except Exception:
            logger.exception("Notification failed")


def _weekly_trigger(settings: Settings) -> CronTrigger:
    hour, minute = str(settings.get("schedule_time")).split(":")
    return CronTrigger(
        day_of_week=str(settings.get("schedule_day")),
        hour=int(hour),
        minute=int(minute),
        timezone=ZoneInfo(str(settings.get("timezone"))),
    )


def _nightly_trigger(settings: Settings) -> CronTrigger:
    hour, minute = str(settings.get("prefetch_time")).split(":")
    return CronTrigger(
        hour=int(hour), minute=int(minute), timezone=ZoneInfo(str(settings.get("timezone")))
    )


def _housekeeping_trigger(settings: Settings) -> CronTrigger:
    hour, minute = str(settings.get("housekeeping_time")).split(":")
    return CronTrigger(
        hour=int(hour), minute=int(minute), timezone=ZoneInfo(str(settings.get("timezone")))
    )


def next_weekly_run(settings: Settings, now: datetime) -> datetime | None:
    """When the weekly run fires next (None if the schedule settings are invalid)."""
    try:
        return _weekly_trigger(settings).get_next_fire_time(None, now)
    except (ValueError, KeyError):
        return None


def build_scheduler(runner: Runner, settings: Settings) -> BackgroundScheduler:
    scheduler = BackgroundScheduler(timezone=ZoneInfo(str(settings.get("timezone"))))
    scheduler.add_job(
        runner.scheduled_attempt, _weekly_trigger(settings), id=WEEKLY_JOB, **JOB_OPTIONS
    )
    scheduler.add_job(
        runner.prefetch, _nightly_trigger(settings), id=NIGHTLY_JOB, **JOB_OPTIONS
    )
    scheduler.add_job(
        runner.housekeeping, _housekeeping_trigger(settings), id=HOUSEKEEPING_JOB, **JOB_OPTIONS
    )
    scheduler.add_job(
        runner.night_downloads, _nightly_trigger(settings), id=NIGHT_DOWNLOADS_JOB, **JOB_OPTIONS
    )
    runner.attach(scheduler)
    return scheduler


def reschedule(scheduler: BackgroundScheduler, settings: Settings) -> None:
    scheduler.reschedule_job(WEEKLY_JOB, trigger=_weekly_trigger(settings))
    scheduler.reschedule_job(NIGHTLY_JOB, trigger=_nightly_trigger(settings))
    scheduler.reschedule_job(HOUSEKEEPING_JOB, trigger=_housekeeping_trigger(settings))
    scheduler.reschedule_job(NIGHT_DOWNLOADS_JOB, trigger=_nightly_trigger(settings))
