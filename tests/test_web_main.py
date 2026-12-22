import json
import re
import time
from datetime import UTC, datetime
from html import unescape
from typing import get_args

import pytest

from scout.db import kv_set
from scout.i18n import t
from scout.models import RejectReason
from scout.settings import Settings, save_settings
from scout.web import queries
from web_helpers import client_for, configure, csrf, logged_in_client, login


def ts(y, mo, d, h=12, mi=0):
    return int(datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp())


def add_run(conn, started=None, status="success", stage="done", error=None, warnings=(), stats=None,
            trigger="manual"):
    cur = conn.execute(
        "INSERT INTO runs (trigger, started_at, status, stage, error, warnings, stats) VALUES (?,?,?,?,?,?,?)",
        (trigger, started or ts(2026, 11, 22), status, stage, error, json.dumps(list(warnings)), json.dumps(stats or {})),
    )
    conn.commit()
    return cur.lastrowid


def add_sug(conn, run_id, verdict="pending", published=None, liked=None, title="Song", reason="Because", **kw):
    conn.execute(
        "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, recording_mbid, reason, "
        "confidence, source, published_at, liked_at, verdict, verdict_signal) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_id, kw.get("category", "new"), "Seed", kw.get("artist", "Artist"), "a-mbid", title, kw.get("mbid", "rec-1"),
         reason, "high", "llm", published, liked, verdict, kw.get("signal")),
    )
    conn.commit()


class FakeRunner:
    def __init__(self, result=42, running=False):
        self.result, self.running = result, running

    def run_manual(self):
        return self.result

    def is_running(self):
        return self.running

    def downloads_running(self):
        return False


def published_run(conn, published, verdicts):
    run_id = add_run(conn, started=published - 600)
    for i, v in enumerate(verdicts):
        add_sug(conn, run_id, verdict=v, published=published, title=f"Song {i}", mbid=f"rec-{run_id}-{i}")
    return run_id


def test_history_lists_weeks_with_success_rate(conn):
    first = published_run(conn, ts(2026, 11, 8), ["success", "failure"])
    second = published_run(conn, ts(2026, 11, 15), ["success", "success", "success", "failure", "void", "pending"])
    client = logged_in_client(conn)

    page = client.get("/")
    assert page.status_code == 200
    assert "75%" in page.text and "50%" in page.text
    assert "2026-W45" in page.text and "2026-W46" in page.text
    assert f"/runs/{first}/tracks" in page.text and f"/runs/{second}/tracks" in page.text
    assert page.text.index("2026-W46") < page.text.index("2026-W45")  # latest first


def test_list_weeks_counts_and_excludes_unpublished_runs(conn):
    run_id = published_run(conn, ts(2026, 11, 15), ["success", "failure", "void", "pending", "pending"])
    add_sug(conn, run_id, verdict="success", published=ts(2026, 11, 16))  # MIN(published_at) wins
    unpublished = add_run(conn)
    add_sug(conn, unpublished, published=None)
    only_void = published_run(conn, ts(2026, 11, 1), ["void"])

    weeks = {w.run_id: w for w in queries.list_weeks(conn, "UTC")}
    assert unpublished not in weeks
    w = weeks[run_id]
    assert (w.tracks, w.successes, w.failures, w.pending, w.void) == (6, 2, 1, 2, 1)
    assert w.published_at == ts(2026, 11, 15) and w.success_rate == pytest.approx(2 / 3)
    assert weeks[only_void].success_rate is None


def test_week_label_uses_timezone(conn):
    # Sunday 23:30 UTC is already Monday in Paris: next ISO week.
    run_id = published_run(conn, ts(2026, 11, 15, 23, 30), ["success"])
    assert queries.list_weeks(conn, "UTC")[0].week == "2026-W46"
    assert queries.list_weeks(conn, "Europe/Paris")[0].week == "2026-W47"
    assert run_id


def test_week_detail_shows_reason_and_like(conn):
    run_id = add_run(conn)
    add_sug(conn, run_id, verdict="success", published=ts(2026, 11, 22), liked=ts(2026, 11, 23),
            reason="Shares <b>moody</b> synths", title="Liked Song", mbid="mbid-liked", signal="favorite")
    add_sug(conn, run_id, verdict="pending", published=ts(2026, 11, 22), title="Plain Song", mbid="mbid-plain")
    client = logged_in_client(conn)

    page = client.get(f"/runs/{run_id}/tracks")
    assert page.status_code == 200
    assert "Shares &lt;b&gt;moody&lt;/b&gt; synths" in page.text
    assert "https://musicbrainz.org/recording/mbid-liked" in page.text
    assert page.text.count("❤") == 1 and t("track.liked") in page.text
    assert t("verdict.success") in page.text and t("verdict.pending") in page.text
    assert "2026-W47" in page.text
    assert client.get("/runs/9999/tracks").status_code == 404


def test_week_detail_rejection_breakdown_and_valid_rate(conn):
    run_id = add_run(conn, stats={"valid_rate": 62.5})
    add_sug(conn, run_id, published=ts(2026, 11, 22))
    for reason, n in (("artist_not_found", 2), ("duplicate", 1)):
        for _ in range(n):
            conn.execute(
                "INSERT INTO rejections (run_id, round, category, seed, artist, titles, reason) VALUES (?,?,?,?,?,?,?)",
                (run_id, 1, "new", "s", "a", "[]", reason),
            )
    conn.commit()
    page = logged_in_client(conn).get(f"/runs/{run_id}/tracks").text
    assert t("reject.artist_not_found") in page and t("reject.duplicate") in page
    assert "62.5%" in page
    assert queries.rejection_counts(conn, run_id) == [("artist_not_found", 2), ("duplicate", 1)]


def test_times_use_configured_timezone(conn):
    run_id = add_run(conn)
    add_sug(conn, run_id, published=ts(2026, 11, 22, 20, 5))
    configure(conn)
    save_settings(conn, Settings.load(conn, {}), {"timezone": "Asia/Tokyo"})
    client = client_for(conn)
    login(client)
    assert "2026-11-23 05:05" in client.get(f"/runs/{run_id}/tracks").text


def test_run_now_redirects_to_run_page(conn):
    client = logged_in_client(conn, runner=FakeRunner(42))
    r = client.post("/run", data={"csrf": csrf(client, "/")})
    assert r.status_code == 303 and r.headers["location"] == "/runs/42"


def test_run_now_busy_flashes_once(conn):
    client = logged_in_client(conn, runner=FakeRunner(None))
    r = client.post("/run", data={"csrf": csrf(client, "/")})
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert t("run.busy") in client.get("/").text
    assert t("run.busy") not in client.get("/").text


def test_run_now_requires_csrf(conn):
    client = logged_in_client(conn, runner=FakeRunner(42))
    assert client.post("/run", data={"csrf": "wrong"}).status_code == 400


def test_status_partial_stops_polling_when_done(conn):
    running = add_run(conn, status="running", stage="generate")
    done = add_run(conn, status="success", stage="done")
    client = logged_in_client(conn)

    live = client.get(f"/runs/{running}/status").text
    assert 'hx-trigger="every 2s"' in live and 'hx-swap="outerHTML"' in live
    assert f'hx-get="/runs/{running}/status"' in live
    finished = client.get(f"/runs/{done}/status").text
    assert "hx-trigger" not in finished and "hx-get" not in finished
    assert client.get("/runs/9999/status").status_code == 404
    assert client.get("/runs/9999").status_code == 404


def test_run_page_marks_stages(conn):
    running = add_run(conn, status="running", stage="learn")
    client = logged_in_client(conn)
    page = client.get(f"/runs/{running}").text
    assert f'hx-get="/runs/{running}/status"' in page
    stages = re.findall(r'data-stage="(\w+)" data-state="(\w+)"', page)
    assert stages == [("sync", "done"), ("learn", "current"), ("generate", "pending"),
                      ("publish", "pending")]


def test_run_page_failure_shows_escaped_error_and_warnings(conn):
    run_id = add_run(conn, status="failed", stage="generate", error="<script>boom</script>", warnings=["LB slow"])
    page = logged_in_client(conn).get(f"/runs/{run_id}/status").text
    assert "&lt;script&gt;boom&lt;/script&gt;" in page and "<script>boom" not in page
    assert "LB slow" in page
    assert re.findall(r'data-stage="(\w+)" data-state="(\w+)"', page)[2] == ("generate", "failed")


def progress(conn, run_id, step, done=0, total=0, accepted=23):
    kv_set(conn, "run_progress", json.dumps(
        {"run_id": run_id, "step": step, "done": done, "total": total, "accepted": accepted, "target": 50}))


@pytest.mark.parametrize(("step", "done", "total"), [("ask", 3, 9), ("check", 12, 42), ("replace", 2, 3), ("fallback", 0, 0)])
def test_run_page_shows_how_far_the_generation_is(conn, step, done, total):
    run_id = add_run(conn, status="running", stage="generate", started=int(time.time()) - 400)
    progress(conn, run_id, step, done, total)
    page = unescape(logged_in_client(conn).get(f"/runs/{run_id}/status").text)
    assert '<progress max="50" value="23"' in page and t("run.progress.accepted", done=23, total=50) in page
    assert t(f"run.progress.{step}", done=done, total=total) in page
    assert t("run.elapsed", minutes=6) in page


def test_run_page_ignores_the_progress_of_another_run(conn):
    run_id = add_run(conn, status="running", stage="generate")
    progress(conn, run_id + 1, "ask", 3, 9)
    assert "<progress" not in logged_in_client(conn).get(f"/runs/{run_id}/status").text


def downloads_of(conn, run_id, *statuses):
    ids = [r[0] for r in conn.execute("SELECT id FROM suggestions WHERE run_id = ? ORDER BY id", (run_id,))]
    conn.executemany("INSERT INTO downloads (suggestion_id, status, updated_at) VALUES (?, ?, 0)", list(zip(ids, statuses)))
    conn.commit()


def test_run_page_follows_the_downloads_after_publishing(conn):
    run_id = published_run(conn, int(time.time()) - 60, ["pending"] * 4)
    downloads_of(conn, run_id, "done", "missing", "downloading", "pending")
    client = logged_in_client(conn)
    page = client.get(f"/runs/{run_id}/status").text
    assert 'data-stage="download" data-state="current"' in page and "hx-trigger" in page
    assert t("run.status.downloading") in page and '<progress max="4" value="2"' in page
    assert t("run.progress.downloads", done=1, missing=1, left=2) in unescape(page)
    assert f'href="/runs/{run_id}/tracks"' in page  # the week can already be opened

    conn.execute("UPDATE downloads SET status = 'done' WHERE status IN ('pending', 'downloading')")
    conn.commit()
    page = client.get(f"/runs/{run_id}/status").text
    assert 'data-stage="download" data-state="done"' in page and "hx-trigger" not in page
    assert t("run.status.success") in page and t("run.progress.downloaded", done=3, missing=1) in unescape(page)


def test_run_page_waits_for_the_downloads_to_be_queued(conn):
    save_settings(conn, Settings.load(conn, {}), {"slskd_url": "http://slskd", "slskd_api_key": "k"})
    client = logged_in_client(conn)
    fresh = published_run(conn, int(time.time()), ["pending"])
    old = published_run(conn, ts(2026, 11, 22), ["pending"])  # published before slskd was set up
    conn.execute("UPDATE runs SET finished_at = ? WHERE id = ?", (int(time.time()), fresh))
    conn.execute("UPDATE runs SET finished_at = started_at + 600 WHERE id = ?", (old,))
    conn.commit()
    page = client.get(f"/runs/{fresh}/status").text
    assert 'data-stage="download" data-state="current"' in page and "hx-trigger" in page
    page = client.get(f"/runs/{old}/status").text
    assert 'data-stage="download"' not in page and "hx-trigger" not in page
    assert t("run.duration", minutes=10) in page


def test_run_page_announces_the_download_stage_only_with_slskd(conn):
    run_id = add_run(conn, status="running", stage="sync")
    client = logged_in_client(conn)
    assert 'data-stage="download"' not in client.get(f"/runs/{run_id}/status").text
    save_settings(conn, Settings.load(conn, {}), {"slskd_url": "http://slskd", "slskd_api_key": "k"})
    assert 'data-stage="download" data-state="pending"' in client.get(f"/runs/{run_id}/status").text


def test_playlist_link_in_header(conn):
    client = logged_in_client(conn)
    assert "listenbrainz.org/playlist/" not in client.get("/").text
    kv_set(conn, "playlist_mbid", "abc-123")
    page = client.get("/").text
    assert 'href="https://listenbrainz.org/playlist/abc-123"' in page
    assert 'href="https://listenbrainz.org/playlist/abc-123"' in client.get("/settings").text


def test_empty_state_explains_first_run_and_downloads(conn):
    page = logged_in_client(conn).get("/").text
    assert t("history.empty") in page and t("history.empty_downloads") in page
    assert 'action="/run"' in page


def test_dynamic_locale_keys_exist():
    from scout.web.routes_main import STAGES

    keys = [f"stage.{s}" for s in (*STAGES, "download")]
    keys += [f"stage.state.{s}" for s in ("done", "current", "failed", "pending")]
    keys += [f"run.status.{s}" for s in ("running", "downloading", "success", "failed", "insufficient")]
    keys += [f"verdict.{v}" for v in ("success", "failure", "void", "pending")]
    keys += [f"category.{c}" for c in ("new", "known")]
    keys += [f"signal.{s}" for s in ("favorite", "relisten", "superseded", "never_downloaded", "timeout")]
    keys += [f"reject.{r}" for r in get_args(RejectReason)]
    keys += [f"trigger.{r}" for r in ("scheduled", "manual", "eval")]
    assert [k for k in keys if t(k) == k] == []


def add_rejection(conn, run_id, reason="artist_not_found"):
    conn.execute(
        "INSERT INTO rejections (run_id, round, category, seed, artist, titles, reason) VALUES (?,?,?,?,?,?,?)",
        (run_id, 0, "new", "s", "a", "[]", reason),
    )
    conn.commit()


def unpublished_runs(conn):
    """A failed, an insufficient and an eval run (none published) plus a running one."""
    failed = add_run(conn, started=ts(2026, 11, 20), status="failed", stage="sync",
                     stats={"proposals": 0, "valid_rate": 0.0}, trigger="scheduled")
    short = add_run(conn, started=ts(2026, 11, 21), status="insufficient", stage="generate",
                    stats={"proposals": 50, "valid_rate": 24.0}, trigger="scheduled")
    add_rejection(conn, short)
    evaluation = add_run(conn, started=ts(2026, 11, 22), stats={"proposals": 60, "valid_rate": 75.0},
                         trigger="eval")
    add_sug(conn, evaluation, published=None, title="Eval Song")
    running = add_run(conn, started=ts(2026, 11, 23), status="running", stage="learn")
    return failed, short, evaluation, running


def test_recent_runs_lists_every_run_latest_first(conn):
    failed, short, evaluation, running = unpublished_runs(conn)
    assert [r.run_id for r in queries.recent_runs(conn)] == [running, short, failed]  # no evaluations
    runs = queries.recent_runs(conn, include_evals=True)
    assert [r.run_id for r in runs] == [running, evaluation, short, failed]
    by_id = {r.run_id: r for r in runs}
    assert (by_id[short].trigger, by_id[short].status, by_id[short].valid_rate) == ("scheduled", "insufficient", 24.0)
    assert by_id[evaluation].valid_rate == 75.0
    assert by_id[failed].valid_rate is None and by_id[running].valid_rate is None
    assert by_id[short].has_details and by_id[evaluation].has_details
    assert not by_id[failed].has_details and not by_id[running].has_details


def test_recent_runs_limited_to_20(conn):
    ids = [add_run(conn, started=ts(2026, 11, 1) + i) for i in range(22)]
    assert [r.run_id for r in queries.recent_runs(conn)] == ids[::-1][:20]


def test_history_shows_recent_runs_of_any_status(conn):
    failed, short, evaluation, running = unpublished_runs(conn)
    client = logged_in_client(conn)
    hidden = client.get("/").text
    assert f'href="/runs/{evaluation}"' not in hidden
    assert t("history.show_evals", count=1) in hidden
    page = client.get("/?evals=1").text
    assert t("history.recent_runs") in page and t("history.hide_evals") in page
    for run_id in (failed, short, evaluation, running):
        assert f'href="/runs/{run_id}"' in page
    assert f'href="/runs/{short}/tracks"' in page and f'href="/runs/{evaluation}/tracks"' in page
    assert f'href="/runs/{failed}/tracks"' not in page
    assert t("run.status.insufficient") in page and t("run.status.failed") in page
    assert t("trigger.eval") in page and t("trigger.scheduled") in page
    assert "24.0%" in page and "75.0%" in page
    assert t("history.started") in page and "2026-11-21 13:00" in page  # Europe/Paris


def test_unpublished_run_tracks_page(conn):
    _, short, evaluation, _ = unpublished_runs(conn)
    client = logged_in_client(conn)
    page = client.get(f"/runs/{evaluation}/tracks")
    assert page.status_code == 200
    assert "Eval Song" in page.text and t("week.unpublished") in page.text
    assert "75.0%" in page.text
    page = client.get(f"/runs/{short}/tracks")
    assert page.status_code == 200
    assert t("reject.artist_not_found") in page.text and "24.0%" in page.text
    assert t("week.no_tracks") in page.text and t("week.unpublished") not in page.text


def test_published_run_tracks_page_not_labeled_unpublished(conn):
    run_id = published_run(conn, ts(2026, 11, 15), ["pending"])
    assert t("week.unpublished") not in logged_in_client(conn).get(f"/runs/{run_id}/tracks").text


class LockRunner(FakeRunner):
    def __init__(self, *a, files=None, conn=None, **kw):
        super().__init__(*a, **kw)
        self.files, self.conn, self.reset_calls, self.housekeeping_started = files, conn, [], 0

    def reset(self, delete_files):
        if self.running:
            return None
        self.reset_calls.append(delete_files)
        from scout.reset import reset_recommendations

        return {"counts": reset_recommendations(self.conn), "files": self.files if delete_files else None}

    def start_housekeeping(self):
        if self.running:
            return False
        self.housekeeping_started += 1
        return True


def test_reset_clears_recommendations_after_confirmation(conn):
    published_run(conn, ts(2026, 11, 8), ["success", "failure"])
    client = logged_in_client(conn, runner=LockRunner(conn=conn))
    token = csrf(client, "/settings")

    r = client.post("/settings/reset", data={"csrf": token, "confirm": "on"})

    assert r.status_code == 303 and r.headers["location"] == "/"
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM suggestions").fetchone()[0] == 0
    assert t("reset.done") in client.get("/").text


def test_reset_without_confirmation_deletes_nothing(conn):
    published_run(conn, ts(2026, 11, 8), ["success"])
    client = logged_in_client(conn, runner=LockRunner(conn=conn))
    token = csrf(client, "/settings")

    r = client.post("/settings/reset", data={"csrf": token})

    assert r.status_code == 303 and r.headers["location"] == "/settings/maintenance"
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    assert t("reset.unconfirmed") in client.get("/settings/maintenance").text


def test_reset_refused_while_a_run_is_in_progress(conn):
    published_run(conn, ts(2026, 11, 8), ["success"])
    client = logged_in_client(conn, runner=LockRunner(running=True, conn=conn))
    token = csrf(client, "/settings")

    r = client.post("/settings/reset", data={"csrf": token, "confirm": "on"})

    assert r.status_code == 303 and r.headers["location"] == "/settings/maintenance"
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1
    assert t("run.busy") in client.get("/settings/maintenance").text


def test_reset_requires_csrf(conn):
    published_run(conn, ts(2026, 11, 8), ["success"])
    client = logged_in_client(conn, runner=LockRunner(conn=conn))

    r = client.post("/settings/reset", data={"confirm": "on"})

    assert r.status_code in (400, 403)
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


def test_settings_page_offers_the_reset(conn):
    client = logged_in_client(conn, runner=LockRunner(conn=conn))

    page = client.get("/settings/maintenance").text

    assert 'action="/settings/reset"' in page
    assert 'name="confirm"' in page and "required" in page


def test_reset_can_also_delete_files(conn):
    from scout.housekeeping import Report

    runner = LockRunner(conn=conn, files=Report(mode="wipe", deletes=["a", "b"]))
    client = logged_in_client(conn, runner=runner)
    save_settings(conn, Settings.load(conn, {}), {"jellyfin_url": "http://jf", "jellyfin_api_key": "k",
                                                  "jellyfin_user": "alice"})
    page = client.get("/settings/maintenance").text
    assert 'name="delete_files"' in page
    token = csrf(client, "/settings")

    client.post("/settings/reset", data={"csrf": token, "confirm": "on", "delete_files": "on"})

    assert runner.reset_calls == [True]
    assert t("reset.done_files", count=2) in client.get("/").text


def test_reset_offers_no_file_deletion_without_jellyfin(conn):
    client = logged_in_client(conn, runner=LockRunner(conn=conn))
    assert 'name="delete_files"' not in client.get("/settings/maintenance").text


def test_housekeeping_section_shows_the_trial_report(conn):
    from scout.housekeeping import REPORT_KEY

    save_settings(conn, Settings.load(conn, {}), {"housekeeping_mode": "dry_run"})
    kv_set(conn, REPORT_KEY, json.dumps({
        "mode": "dry_run", "at": ts(2026, 12, 1, 3, 30), "moves": [["A/x.flac", "/music/A/x.flac"]],
        "deletes": ["B/y.flac"], "skipped": [], "errors": ["boom"], "favorites_kept": 0,
    }))
    client = logged_in_client(conn, runner=LockRunner(conn=conn))

    page = client.get("/settings/library").text

    assert t("housekeeping.trial_summary", moves=1, deletes=1) in page
    assert "B/y.flac" in page and "A/x.flac → /music/A/x.flac" in page and "boom" in page
    assert 'action="/housekeeping/run"' in page


def test_housekeeping_section_hidden_when_off_and_never_run(conn):
    client = logged_in_client(conn, runner=LockRunner(conn=conn))
    assert 'action="/housekeeping/run"' not in client.get("/settings/library").text


def test_housekeeping_run_now_starts_it(conn):
    save_settings(conn, Settings.load(conn, {}), {"housekeeping_mode": "on"})
    runner = LockRunner(conn=conn)
    client = logged_in_client(conn, runner=runner)
    token = csrf(client, "/settings")

    r = client.post("/housekeeping/run", data={"csrf": token})

    assert r.status_code == 303 and runner.housekeeping_started == 1
    assert t("housekeeping.started") in client.get("/settings/library").text


def test_history_shows_the_next_run_and_the_playlist(conn):
    kv_set(conn, "playlist_mbid", "pl-9")
    page = logged_in_client(conn).get("/").text
    assert t("history.next_run", when="")[:-1].strip() in page
    assert any(t(f"weekday.{i}") in page for i in range(7))
    assert 'href="https://listenbrainz.org/playlist/pl-9"' in page and t("history.playlist_link") in page


def test_week_page_splits_new_and_known_and_marks_scout_picks(conn):
    run_id = add_run(conn)
    add_sug(conn, run_id, published=ts(2026, 11, 22), title="New Song", artist="Fresh")
    add_sug(conn, run_id, published=ts(2026, 11, 22), title="Old Fav", artist="Known", category="known", mbid="rec-2")
    conn.execute("UPDATE suggestions SET source = 'fallback' WHERE title = 'Old Fav'")
    conn.commit()
    page = logged_in_client(conn).get(f"/runs/{run_id}/tracks").text
    assert page.index(t("week.section.new")) < page.index("New Song") < page.index(t("week.section.known")) < page.index("Old Fav")
    assert page.count(t("track.fallback")) == 1
    assert t("track.verdict_on", date="2026-12-22") in page
    assert t("week.legend") in page


def test_week_page_shows_the_jellyfin_state_only_with_a_library(conn):
    run_id = add_run(conn)
    add_sug(conn, run_id, published=ts(2026, 11, 22), title="Seen Song")
    conn.execute("UPDATE suggestions SET seen_at = 1")
    conn.commit()
    client = logged_in_client(conn)
    assert t("jellyfin.in") not in client.get(f"/runs/{run_id}/tracks").text
    save_settings(conn, Settings.load(conn, {}), {"jellyfin_url": "http://jf", "jellyfin_api_key": "k", "jellyfin_user": "a"})
    assert t("jellyfin.in") in client.get(f"/runs/{run_id}/tracks").text


class RetryRunner(FakeRunner):
    def __init__(self):
        super().__init__()
        self.retried = []

    def retry_downloads(self, run_id):
        self.retried.append(run_id)
        return 1


def week_with_downloads(conn):
    run_id = add_run(conn)
    for i in range(3):
        add_sug(conn, run_id, published=ts(2026, 11, 22), title=f"Song {i}", mbid=f"rec-{i}")
    ids = [r[0] for r in conn.execute("SELECT id FROM suggestions WHERE run_id = ? ORDER BY id", (run_id,))]
    conn.executemany(
        "INSERT INTO downloads (suggestion_id, status, error, updated_at) VALUES (?, ?, ?, 0)",
        [(ids[0], "done", None), (ids[1], "downloading", None), (ids[2], "missing", "no matching file on Soulseek")],
    )
    conn.commit()
    return run_id


def test_week_shows_each_download_state_and_a_retry_button(conn):
    run_id = week_with_downloads(conn)
    configure(conn, password=None)
    env = {"AUTH_DISABLED": "true", "SLSKD_URL": "http://slskd", "SLSKD_API_KEY": "k"}
    runner = RetryRunner()
    client = client_for(conn, env, runner=runner)
    page = client.get(f"/runs/{run_id}/tracks").text
    for key in ("download.done", "download.wait"):
        assert t(key) in page
    assert t("download.missing_because", error="no matching file on Soulseek") in page
    assert "retry-downloads" not in page  # not while a track is still downloading
    conn.execute("UPDATE downloads SET status = 'done' WHERE status = 'downloading'")
    conn.commit()
    assert f'action="/runs/{run_id}/retry-downloads"' in client.get(f"/runs/{run_id}/tracks").text

    r = client.post(f"/runs/{run_id}/retry-downloads", data={"csrf": csrf(client, f"/runs/{run_id}/tracks")})
    assert r.status_code == 303 and r.headers["location"] == f"/runs/{run_id}/tracks"
    assert runner.retried == [run_id]
    assert t("download.retry_started_one") in client.get(f"/runs/{run_id}/tracks").text


def test_no_retry_button_when_nothing_is_missing(conn):
    run_id = week_with_downloads(conn)
    conn.execute("UPDATE downloads SET status = 'done'")
    conn.commit()
    configure(conn, password=None)
    client = client_for(conn, {"AUTH_DISABLED": "true", "SLSKD_URL": "http://slskd", "SLSKD_API_KEY": "k"},
                        runner=RetryRunner())
    assert "retry-downloads" not in client.get(f"/runs/{run_id}/tracks").text


def test_retry_is_hidden_without_slskd_or_during_a_pass_and_refused_when_busy(conn):
    run_id = week_with_downloads(conn)
    conn.execute("UPDATE downloads SET status = 'done' WHERE status = 'downloading'")
    conn.commit()
    configure(conn, password=None)
    assert "retry-downloads" not in client_for(conn, {"AUTH_DISABLED": "true"}, runner=RetryRunner()).get(
        f"/runs/{run_id}/tracks").text

    busy = RetryRunner()
    busy.downloads_running = lambda: True
    busy.retry_downloads = lambda run: None
    client = client_for(conn, {"AUTH_DISABLED": "true", "SLSKD_URL": "http://slskd", "SLSKD_API_KEY": "k"}, runner=busy)
    assert "retry-downloads" not in client.get(f"/runs/{run_id}/tracks").text
    client.post(f"/runs/{run_id}/retry-downloads", data={"csrf": csrf(client, "/settings")})
    assert t("download.retry_busy") in client.get(f"/runs/{run_id}/tracks").text


def test_download_error_is_escaped_in_the_page(conn):
    run_id = week_with_downloads(conn)
    conn.execute("UPDATE downloads SET error = '<b>\"x' WHERE status = 'missing'")
    conn.commit()
    page = logged_in_client(conn).get(f"/runs/{run_id}/tracks").text
    assert "<b>" not in page and "&lt;b&gt;" in page


def test_the_version_is_shown_with_its_release_notes_but_not_before_login(conn):
    from scout import REPO_URL, __version__

    client = logged_in_client(conn)
    for path in ("/", "/settings"):
        assert f'<a href="{REPO_URL}/releases/tag/v{__version__}" rel="noopener">Scout {__version__}</a>' in client.get(path).text
    assert __version__ not in client_for(conn).get("/login").text


def test_the_version_is_not_shown_by_the_wizard(conn):
    from scout import __version__

    assert __version__ not in client_for(conn).get("/setup").text
