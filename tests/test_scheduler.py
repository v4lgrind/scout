import threading
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

import test_pipeline
from scout import scheduler as sched
from scout.db import connect, migrate
from scout.models import GenerationStats
from scout.pipeline import RunResult
from scout.scheduler import Runner, build_scheduler, reschedule
from scout.settings import Settings

NOW = datetime(2026, 11, 29, 21, 0, tzinfo=ZoneInfo("Europe/Paris"))


def make_settings(conn, **extra):
    return Settings.load(conn, {**test_pipeline.ENV, **extra})


class Harness:
    def __init__(self, conn, monkeypatch, results=(), **env):
        self.conn = conn
        self.settings = make_settings(conn, **env)
        self.results = list(results)
        self.notes = []
        self.events = []
        self.retries = []
        self.closed = 0
        self.runs = []
        monkeypatch.setattr(sched, "run_generation", self.fake_run)
        self.runner = Runner(
            self.deps,
            lambda: self.settings,
            notifier=lambda s, n: self.notes.append((n.title, n.message)) or self.events.append(n),
            schedule_retry=lambda when, n: self.retries.append((when, n)),
            now=lambda: NOW,
        )

    def deps(self):
        deps = test_pipeline.make_deps(self.conn)
        deps.close = lambda: setattr(self, "closed", self.closed + 1)
        return deps

    def fake_run(self, deps, trigger, attempt=1, publish=True, run_id=None):
        self.runs.append((trigger, attempt, run_id))
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def result(status="success", error=None, mbid="mbid1", recreated=False, tracks=50):
    return RunResult(1, status, tracks, GenerationStats(), error, [], mbid, recreated)


@pytest.fixture
def conn():
    c = connect(":memory:")
    migrate(c)
    yield c
    c.close()


def test_failure_schedules_next_attempt(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [result("failed", "boom")])
    h.runner.scheduled_attempt(1)
    assert h.retries == [(NOW + timedelta(minutes=60), 2)]
    assert h.notes == []
    assert h.closed == 1


def test_last_attempt_notifies_failure(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [result("failed", "LLM down")])
    h.runner.scheduled_attempt(7)
    assert h.retries == []
    assert h.notes == [("Discovery playlist not generated", "LLM down\nLast week's playlist was kept.")]


def test_insufficient_counts_as_failure(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [result("insufficient", "only 30 tracks"), result("insufficient", "only 30 tracks")])
    h.runner.scheduled_attempt(1)
    assert h.retries[0][1] == 2
    h.runner.scheduled_attempt(7)
    assert len(h.retries) == 1
    assert "only 30 tracks" in h.notes[0][1]


def test_crash_counts_as_failed_attempt(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [RuntimeError("kaput"), RuntimeError("kaput")])
    assert h.runner.scheduled_attempt(1) is None
    assert h.retries == [(NOW + timedelta(minutes=60), 2)]
    h.runner.scheduled_attempt(7)
    assert "kaput" in h.notes[0][1]
    assert h.closed == 2


def test_notifier_exception_does_not_escape(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [result("failed", "x")])
    h.runner._notifier = lambda *a: (_ for _ in ()).throw(RuntimeError("smtp"))
    h.runner.scheduled_attempt(7)


def test_success_notifies_only_if_enabled(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [result()])
    h.runner.scheduled_attempt()
    assert h.notes == []
    h = Harness(conn, monkeypatch, [result()], NOTIFY_ON_SUCCESS="true")
    h.runner.scheduled_attempt()
    assert h.notes == [
        ("Discovery playlist ready", "50 tracks published: https://listenbrainz.org/playlist/mbid1")
    ]


def test_recreated_playlist_notifies(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [result(recreated=True, mbid="new1")])
    h.runner.scheduled_attempt()
    assert h.notes == [
        (
            "Discovery playlist recreated",
            "The old one was deleted on ListenBrainz: https://listenbrainz.org/playlist/new1",
        )
    ]


def test_manual_run_rejected_while_running(conn, monkeypatch):
    h = Harness(conn, monkeypatch)
    assert h.runner.lock.acquire(blocking=False)
    assert h.runner.is_running()
    assert h.runner.run_manual() is None
    h.runner.lock.release()
    assert not h.runner.is_running()


def test_scheduled_attempt_busy_is_failed_attempt(conn, monkeypatch):
    h = Harness(conn, monkeypatch)
    h.runner.lock.acquire()
    assert h.runner.scheduled_attempt(1) is None
    assert h.retries == [(NOW + timedelta(minutes=60), 2)]
    assert h.runs == []


def test_manual_run_creates_run_and_releases_lock(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [result()])
    done = threading.Event()
    orig = h.fake_run

    def run(*a, **k):
        try:
            return orig(*a, **k)
        finally:
            done.set()

    monkeypatch.setattr(sched, "run_generation", run)
    run_id = h.runner.run_manual()
    assert run_id is not None
    assert tuple(conn.execute("SELECT trigger, attempt FROM runs WHERE id = ?", (run_id,)).fetchone()) == ("manual", 1)
    assert done.wait(5)
    h.runner._thread.join(5)
    assert h.runs == [("manual", 1, run_id)]
    assert not h.runner.is_running()
    assert h.closed == 1


def test_manual_run_crash_releases_lock(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [RuntimeError("x")])
    assert h.runner.run_manual() is not None
    h.runner._thread.join(5)
    assert not h.runner.is_running()
    assert h.closed == 1


def test_exclusive_runs_only_when_no_run_is_in_progress(conn, monkeypatch):
    h = Harness(conn, monkeypatch)
    assert h.runner.exclusive(lambda: "done") == "done"
    assert not h.runner.is_running()
    h.runner.lock.acquire()
    assert h.runner.exclusive(lambda: "done") is None
    h.runner.lock.release()



def test_default_now_uses_configured_timezone(conn, monkeypatch):
    h = Harness(conn, monkeypatch, TZ="Asia/Tokyo")
    runner = Runner(h.deps, lambda: h.settings)
    assert runner.now().utcoffset() == timedelta(hours=9)


def test_cron_job_uses_settings(conn):
    s = make_settings(conn)
    scheduler = build_scheduler(Runner(lambda: None, lambda: s), s)
    assert isinstance(scheduler, BackgroundScheduler)
    assert not scheduler.running
    fields = {f.name: str(f) for f in scheduler.get_job("weekly").trigger.fields}
    assert fields["day_of_week"] == "sun"
    assert fields["hour"] == "21"
    assert fields["minute"] == "0"
    assert str(scheduler.get_job("weekly").trigger.timezone) == "Europe/Paris"


def test_reschedule_replaces_weekly_job(conn):
    s = make_settings(conn)
    scheduler = build_scheduler(Runner(lambda: None, lambda: s), s)
    reschedule(scheduler, make_settings(conn, SCHEDULE_DAY="fri", SCHEDULE_TIME="08:30", TZ="UTC"))
    fields = {f.name: str(f) for f in scheduler.get_job("weekly").trigger.fields}
    assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("fri", "8", "30")
    assert {j.id for j in scheduler.get_jobs()} == {"weekly", "nightly", "housekeeping", "night-downloads"}


def test_default_retry_adds_date_job(conn):
    s = make_settings(conn)
    runner = Runner(lambda: None, lambda: s)
    scheduler = build_scheduler(runner, s)
    when = datetime.now(UTC) + timedelta(hours=1)
    runner.schedule_retry(when, 3)
    job = scheduler.get_job("retry-3")
    assert job.args == (3,)
    assert job.trigger.run_date == when


def _store_bad_schedule(conn):
    conn.executemany(
        "INSERT INTO settings (key, value) VALUES (?, ?)",
        [("schedule_day", "funday"), ("schedule_time", "99:99"), ("timezone", "Nowhere/City")],
    )
    conn.commit()


def test_build_scheduler_with_bad_stored_schedule_uses_defaults(conn):
    _store_bad_schedule(conn)
    s = Settings.load(conn, {})
    scheduler = build_scheduler(Runner(lambda: None, lambda: s), s)
    fields = {f.name: str(f) for f in scheduler.get_job("weekly").trigger.fields}
    assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("sun", "21", "0")
    assert str(scheduler.get_job("weekly").trigger.timezone) == "Europe/Paris"


def test_runner_now_with_bad_timezone_uses_default(conn):
    _store_bad_schedule(conn)
    s = Settings.load(conn, {})
    assert str(Runner(lambda: None, lambda: s).now().tzinfo) == "Europe/Paris"


def test_jobs_tolerate_late_scheduler(conn):
    s = make_settings(conn)
    runner = Runner(lambda: None, lambda: s)
    scheduler = build_scheduler(runner, s)
    runner.schedule_retry(datetime.now(UTC) + timedelta(hours=1), 2)
    for job_id in ("weekly", "retry-2"):
        job = scheduler.get_job(job_id)
        assert job.misfire_grace_time == 6 * 3600
        assert job.coalesce is True


def test_nightly_job_defaults(conn):
    s = make_settings(conn)
    scheduler = build_scheduler(Runner(lambda: None, lambda: s), s)
    job = scheduler.get_job("nightly")
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert (fields["hour"], fields["minute"]) == ("3", "30")
    assert str(job.trigger.timezone) == "Europe/Paris"
    assert job.misfire_grace_time == 6 * 3600 and job.coalesce is True


def test_reschedule_updates_nightly_job(conn):
    s = make_settings(conn)
    scheduler = build_scheduler(Runner(lambda: None, lambda: s), s)
    reschedule(scheduler, make_settings(conn, PREFETCH_TIME="01:05", TZ="UTC"))
    job = scheduler.get_job("nightly")
    fields = {f.name: str(f) for f in job.trigger.fields}
    assert (fields["hour"], fields["minute"]) == ("1", "5")
    assert str(job.trigger.timezone) == "UTC"


def test_runner_prefetch_runs_and_closes(conn, monkeypatch):
    h = Harness(conn, monkeypatch)
    monkeypatch.setattr(sched, "prefetch", lambda deps: {"artists": 1})
    assert h.runner.prefetch() == {"artists": 1}
    assert h.closed == 1 and not h.runner.lock.locked()


def test_runner_prefetch_skips_when_busy(conn, monkeypatch):
    h = Harness(conn, monkeypatch)
    monkeypatch.setattr(sched, "prefetch", lambda deps: pytest.fail("must not run"))
    h.runner.lock.acquire()
    assert h.runner.prefetch() is None
    assert h.runner.lock.locked()  # still held by the other run
    assert h.closed == 0


def test_runner_prefetch_never_raises(conn, monkeypatch):
    h = Harness(conn, monkeypatch)

    def boom(deps):
        raise RuntimeError("x")

    monkeypatch.setattr(sched, "prefetch", boom)
    assert h.runner.prefetch() is None
    assert h.closed == 1 and not h.runner.lock.locked()

    def no_deps():
        raise RuntimeError("no deps")

    h.runner._deps_factory = no_deps
    assert h.runner.prefetch() is None
    assert not h.runner.lock.locked()


def test_housekeeping_skipped_when_off(conn, monkeypatch):
    h = Harness(conn, monkeypatch)
    monkeypatch.setattr(sched.housekeeping, "run_configured", lambda *a: pytest.fail("must not run"))
    assert h.runner.housekeeping() is None


def test_housekeeping_runs_closes_and_notifies_errors(conn, monkeypatch):
    h = Harness(conn, monkeypatch, HOUSEKEEPING_MODE="on")
    report = sched.housekeeping.Report(mode="on", errors=["delete x: denied"])
    monkeypatch.setattr(sched.housekeeping, "run_configured", lambda *a: report)

    assert h.runner.housekeeping() is report

    assert h.closed == 1
    assert h.notes == [("Discoveries housekeeping had errors", "delete x: denied")]
    assert not h.runner.is_running()


def test_housekeeping_skipped_while_busy(conn, monkeypatch):
    h = Harness(conn, monkeypatch, HOUSEKEEPING_MODE="dry_run")
    monkeypatch.setattr(sched.housekeeping, "run_configured", lambda *a: pytest.fail("must not run"))
    h.runner.lock.acquire()
    assert h.runner.housekeeping() is None
    assert h.runner.start_housekeeping() is False
    h.runner.lock.release()


def test_housekeeping_crash_releases_the_lock(conn, monkeypatch):
    h = Harness(conn, monkeypatch, HOUSEKEEPING_MODE="on")

    def boom(*a):
        raise RuntimeError("x")

    monkeypatch.setattr(sched.housekeeping, "run_configured", boom)
    assert h.runner.housekeeping() is None
    assert not h.runner.is_running()


def test_reset_forgets_recommendations_and_wipes_files_on_request(conn, monkeypatch):
    h = Harness(conn, monkeypatch)
    conn.execute("INSERT INTO runs (trigger, started_at, status) VALUES ('manual', 1, 'success')")
    conn.commit()
    wiped = []
    monkeypatch.setattr(
        sched.housekeeping, "wipe", lambda c, lib, root, now: wiped.append(root) or "files-report"
    )
    h_deps = h.deps

    def deps_with_library():
        deps = h_deps()
        deps.library = object()
        return deps

    h.runner._deps_factory = deps_with_library

    out = h.runner.reset(delete_files=True)

    assert out["counts"]["runs"] == 1 and out["files"] == "files-report"
    assert len(wiped) == 1
    assert h.runner.reset(delete_files=False)["files"] is None
    assert not h.runner.is_running()


def test_reset_refused_while_busy(conn, monkeypatch):
    h = Harness(conn, monkeypatch)
    h.runner.lock.acquire()
    assert h.runner.reset(delete_files=False) is None
    h.runner.lock.release()


def test_notifications_carry_the_event_and_playlist_details(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [result(recreated=True, mbid="new1", tracks=42)])
    h.runner.scheduled_attempt(1)
    n = h.events[0]
    assert (n.event, n.playlist_url, n.tracks) == ("playlist_recreated", "https://listenbrainz.org/playlist/new1", 42)
    assert n.week and n.week.count("-W") == 1


def test_a_final_failure_sends_run_failed(conn, monkeypatch):
    h = Harness(conn, monkeypatch, [result(status="failed", error="LLM down")], RETRY_COUNT="0")
    h.runner.scheduled_attempt(1)
    assert [n.event for n in h.events] == ["run_failed"]


SLSKD = {"SLSKD_URL": "http://slskd:5030", "SLSKD_API_KEY": "k", "NOTIFY_ON_SUCCESS": "true"}


class DownloadHarness(Harness):
    def __init__(self, conn, monkeypatch, results=(), job_result=None, **env):
        super().__init__(conn, monkeypatch, results, **env)
        self.passes = []
        self.job_result = job_result or sched.download_job.JobResult(done=38, total=50, in_jellyfin=37)
        self.runner._download = self.fake_download
        self.runner._spawn = lambda fn: fn()

    def fake_download(self, deps, run_id, pass_no, update_playlist=True):
        self.passes.append((run_id, pass_no, update_playlist))
        return self.job_result


def add_suggestions(conn, run_id, n=2):
    conn.execute("INSERT INTO runs (id, trigger, started_at, status) VALUES (?, 'manual', 1, 'success')", (run_id,))
    for i in range(n):
        conn.execute(
            "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, recording_mbid, "
            "reason, confidence, source) VALUES (?, 'new', 's', 'A', 'a', ?, ?, 'r', 'high', 'llm')",
            (run_id, f"T{i}", f"r{run_id}{i}"),
        )
    conn.commit()


def test_published_run_is_downloaded_and_one_notification_counts_the_tracks(conn, monkeypatch):
    add_suggestions(conn, 1)
    h = DownloadHarness(conn, monkeypatch, [result()], **SLSKD)
    h.runner.scheduled_attempt(1)
    assert h.passes == [(1, 1, True)]
    assert conn.execute("SELECT count(*) FROM downloads").fetchone()[0] == 2
    assert h.notes == [("Discovery playlist ready",
                        "37/50 tracks in Jellyfin: https://listenbrainz.org/playlist/mbid1")]
    assert h.events[0].event == "downloads_done"


def test_without_slskd_the_publish_notification_stays(conn, monkeypatch):
    h = DownloadHarness(conn, monkeypatch, [result()], NOTIFY_ON_SUCCESS="true")
    h.runner.scheduled_attempt(1)
    assert h.passes == []
    assert h.events[0].event == "playlist_published"


def test_manual_run_downloads_without_notifying(conn, monkeypatch):
    add_suggestions(conn, 1)
    h = DownloadHarness(conn, monkeypatch, [result()], **SLSKD)
    h.runner._spawn = lambda fn: fn()
    monkeypatch.setattr(sched.threading, "Thread", lambda target, args, daemon: type(
        "T", (), {"start": lambda self: target(*args)})())
    h.runner.run_manual()
    assert h.passes == [(1, 1, True)] and h.notes == []


def test_night_pass_retries_missing_tracks_once_and_only_the_latest_run_updates_the_playlist(conn, monkeypatch):
    add_suggestions(conn, 1)
    add_suggestions(conn, 2)
    for run_id in (1, 2):
        sched.downloads.queue(conn, run_id, now_ts=0)
    conn.execute("UPDATE downloads SET status = 'missing'")
    conn.commit()
    h = DownloadHarness(conn, monkeypatch, **SLSKD)

    h.runner.night_downloads()
    assert h.passes == [(1, 2, False), (2, 2, True)]
    assert [tuple(r) for r in conn.execute("SELECT DISTINCT status, pass_no FROM downloads")] == [("pending", 2)]

    conn.execute("UPDATE downloads SET status = 'missing'")
    conn.commit()
    h.runner.night_downloads()
    assert h.passes[2:] == [(2, 2, True)]  # nothing retried again; the latest playlist is refreshed
    assert {r[0] for r in conn.execute("SELECT status FROM downloads")} == {"missing"}
    assert h.notes == []


def test_restart_resumes_the_interrupted_pass_without_requeueing(conn, monkeypatch):
    add_suggestions(conn, 1)
    sched.downloads.queue(conn, 1, now_ts=0)
    conn.execute("DELETE FROM downloads WHERE suggestion_id = 2")  # one track only was queued
    conn.execute("INSERT INTO kv (key, value) VALUES ('download_pass', '{\"run_id\": 1, \"pass_no\": 2, \"started_at\": 5}')")
    conn.commit()
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    assert h.runner.resume_downloads() is True
    assert h.passes == [(1, 2, True)]
    assert conn.execute("SELECT count(*) FROM downloads").fetchone()[0] == 1


def test_run_published_during_a_pass_is_queued_and_waits_for_it(conn, monkeypatch):
    add_suggestions(conn, 1)
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    waiting = []
    h.runner._spawn = waiting.append
    with h.runner.download_lock:
        assert h.runner.start_download(1, notify_url="u") is True
    assert conn.execute("SELECT count(*) FROM downloads").fetchone()[0] == 2  # queued at once
    waiting[0]()
    assert h.passes == [(1, 1, True)] and len(h.notes) == 1


def test_resuming_an_older_run_leaves_the_playlist_to_the_latest(conn, monkeypatch):
    add_suggestions(conn, 1)
    add_suggestions(conn, 2)
    for run_id in (1, 2):
        sched.downloads.queue(conn, run_id, now_ts=0)
    conn.execute("INSERT INTO kv (key, value) VALUES ('download_pass', '{\"run_id\": 1, \"pass_no\": 2, \"started_at\": 5}')")
    conn.commit()
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    h.runner.resume_downloads()
    assert h.passes == [(1, 2, False), (2, 1, True)]  # run 2 was queued behind it


def test_start_over_is_refused_while_a_pass_runs(conn, monkeypatch):
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    with h.runner.download_lock:
        assert h.runner.reset(delete_files=False) is None
    assert h.runner.reset(delete_files=False) is not None


def test_crashing_download_is_logged_not_raised(conn, monkeypatch):
    add_suggestions(conn, 1)
    h = DownloadHarness(conn, monkeypatch, **SLSKD)

    def boom(*a, **k):
        raise RuntimeError("disk full")

    h.runner._download = boom
    h.runner.start_download(1, notify_url="u")
    assert not h.runner.download_lock.locked() and h.notes == []
    # Its tracks are missing, so the night pass retries them.
    assert {r[0] for r in conn.execute("SELECT status FROM downloads")} == {"missing"}
    assert sched.downloads.runs_with_missing(conn, pass_no=1) == [1]
    h.runner.night_downloads()
    assert not h.runner.download_lock.locked()


def test_retry_puts_missing_tracks_back_and_downloads_them(conn, monkeypatch):
    add_suggestions(conn, 1)
    sched.downloads.queue(conn, 1, now_ts=0)
    conn.execute("UPDATE downloads SET status = 'missing' WHERE suggestion_id = 1")
    conn.execute("UPDATE downloads SET status = 'done' WHERE suggestion_id = 2")
    conn.commit()
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    assert h.runner.retry_downloads(1) == 1
    assert h.passes == [(1, sched.RETRY_PASS, True)] and h.notes == []
    assert h.runner.retry_downloads(1) == 0  # the fake pass left it pending: nothing missing now


def test_restart_resumes_runs_that_were_waiting_behind_the_interrupted_pass(conn, monkeypatch):
    add_suggestions(conn, 1)
    add_suggestions(conn, 2)
    for run_id in (1, 2):
        sched.downloads.queue(conn, run_id, now_ts=0)
    conn.execute("INSERT INTO kv (key, value) VALUES ('download_pass', '{\"run_id\": 1, \"pass_no\": 1, \"started_at\": 5}')")
    conn.commit()
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    assert h.runner.resume_downloads() is True
    assert h.passes == [(1, 1, False), (2, 1, True)]


def test_night_pass_skips_runs_already_superseded(conn, monkeypatch):
    add_suggestions(conn, 1)
    sched.downloads.queue(conn, 1, now_ts=0)
    conn.execute("UPDATE downloads SET status = 'missing'")
    conn.execute("UPDATE suggestions SET verdict = 'void', verdict_signal = 'superseded'")
    conn.commit()
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    h.runner.night_downloads()
    assert {r[0] for r in conn.execute("SELECT status FROM downloads")} == {"missing"}  # not retried


def test_night_pass_refreshes_a_complete_latest_playlist(conn, monkeypatch):
    add_suggestions(conn, 1)
    sched.downloads.queue(conn, 1, now_ts=0)
    conn.execute("UPDATE downloads SET status = 'done'")
    conn.commit()
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    h.runner.night_downloads()
    assert h.passes == [(1, 2, True)]


def test_a_queued_pass_really_waits_for_the_running_one(conn, monkeypatch):
    add_suggestions(conn, 1)
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    threads = []
    h.runner._spawn = lambda fn: threads.append(threading.Thread(target=fn)) or threads[-1].start()
    with h.runner.download_lock:
        h.runner.start_download(1, notify_url=None)
        threads[0].join(timeout=0.2)
        assert threads[0].is_alive() and h.passes == []
    threads[0].join(timeout=5)
    assert h.passes == [(1, 1, True)]


def test_housekeeping_waits_for_a_download_pass(conn, monkeypatch):
    h = DownloadHarness(conn, monkeypatch, HOUSEKEEPING_MODE="dry_run", **SLSKD)
    ran = []
    monkeypatch.setattr(h.runner, "_housekeeping", lambda settings: ran.append(1))
    with h.runner.download_lock:
        thread = threading.Thread(target=h.runner.housekeeping)
        thread.start()
        thread.join(timeout=0.2)
        assert thread.is_alive() and ran == []
    thread.join(timeout=5)
    assert ran == [1]


def test_retry_is_refused_while_a_pass_runs_or_without_slskd(conn, monkeypatch):
    add_suggestions(conn, 1)
    sched.downloads.queue(conn, 1, now_ts=0)
    conn.execute("UPDATE downloads SET status = 'missing'")
    conn.commit()
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    with h.runner.download_lock:
        assert h.runner.retry_downloads(1) is None
    assert DownloadHarness(conn, monkeypatch).runner.retry_downloads(1) is None
    assert {r[0] for r in conn.execute("SELECT status FROM downloads")} == {"missing"}


def test_older_downloads_are_tagged_in_the_background_and_a_failure_is_only_logged(conn, monkeypatch):
    h = DownloadHarness(conn, monkeypatch, **SLSKD)
    calls = []

    def complete(deps):
        calls.append(h.runner.downloads_running())  # never while a pass files tracks
        raise RuntimeError("ListenBrainz down")

    monkeypatch.setattr(sched.download_job, "complete_tags", complete)
    h.runner.complete_tags()
    assert calls == [True] and not h.runner.downloads_running()
