import pytest

from scout import downloads


def add_run(conn, run_id=1, titles=("Song 2", "Parklife")):
    conn.execute("INSERT INTO runs (id, trigger, started_at, status) VALUES (?, 'manual', 1, 'success')", (run_id,))
    for title in titles:
        conn.execute(
            "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, "
            "recording_mbid, reason, confidence, source) "
            "VALUES (?, 'new', 'S', 'Blur', 'b', ?, ?, 'why', 'high', 'llm')",
            (run_id, title, f"rec-{title}"),
        )
    conn.commit()


def test_queue_adds_one_pending_row_per_track_once(conn):
    add_run(conn)
    assert downloads.queue(conn, 1, now_ts=10) == 2
    assert downloads.queue(conn, 1, now_ts=20) == 0  # a second call does not duplicate
    rows = downloads.unfinished(conn)
    assert [(r.title, r.status, r.pass_no, r.attempts) for r in rows] == [
        ("Song 2", "pending", 1, 0), ("Parklife", "pending", 1, 0)]
    assert rows[0].artist == "Blur" and rows[0].recording_mbid == "rec-Song 2"


def test_update_and_unfinished_keep_only_tracks_still_in_progress(conn):
    add_run(conn)
    downloads.queue(conn, 1, now_ts=10)
    first, second = downloads.unfinished(conn)
    downloads.update(conn, first.suggestion_id, now_ts=30, status="downloading", username="alice",
                     filename="@@a\\Song 2.flac", size=9, transfer_id="t1", attempts=1)
    downloads.update(conn, second.suggestion_id, now_ts=30, status="done", path="/d/Blur/Blur/Song 2.flac")

    (row,) = downloads.unfinished(conn)
    assert (row.status, row.username, row.filename, row.size, row.transfer_id, row.attempts, row.updated_at) == (
        "downloading", "alice", "@@a\\Song 2.flac", 9, "t1", 1, 30)


def test_update_refuses_unknown_or_no_columns_and_leaves_the_row(conn):
    add_run(conn)
    downloads.queue(conn, 1, now_ts=10)
    row = downloads.unfinished(conn)[0]
    with pytest.raises(ValueError):
        downloads.update(conn, row.suggestion_id, now_ts=1, **{"status = 'done'; --": "x"})
    with pytest.raises(ValueError):
        downloads.update(conn, row.suggestion_id, now_ts=1)
    assert downloads.unfinished(conn)[0] == row


def test_update_of_a_deleted_row_says_so(conn):
    assert downloads.update(conn, 999, now_ts=1, status="done") is False


def test_retry_missing_puts_only_missing_tracks_back_for_a_new_pass(conn):
    add_run(conn)
    downloads.queue(conn, 1, now_ts=10)
    first, second = downloads.unfinished(conn)
    downloads.update(conn, first.suggestion_id, now_ts=20, status="missing", attempts=3, error="no file")
    downloads.update(conn, second.suggestion_id, now_ts=20, status="done")

    assert downloads.retry_missing(conn, 1, pass_no=2, now_ts=30) == 1
    (row,) = downloads.unfinished(conn)
    assert (row.suggestion_id, row.status, row.pass_no, row.attempts, row.error) == (
        first.suggestion_id, "pending", 2, 0, None)


def test_summary_counts_tracks_by_state(conn):
    add_run(conn, titles=("A", "B", "C"))
    downloads.queue(conn, 1, now_ts=10)
    a, b, _c = downloads.unfinished(conn)
    downloads.update(conn, a.suggestion_id, now_ts=20, status="done")
    downloads.update(conn, b.suggestion_id, now_ts=20, status="missing")
    assert downloads.summary(conn, 1) == {"done": 1, "missing": 1, "pending": 1}
    assert downloads.summary(conn, 99) == {}


def test_runs_with_missing_tracks(conn):
    add_run(conn, 1, titles=("A",))
    add_run(conn, 2, titles=("B",))
    downloads.queue(conn, 1, now_ts=10)
    downloads.queue(conn, 2, now_ts=10)
    (a,) = [r for r in downloads.unfinished(conn) if r.run_id == 1]
    downloads.update(conn, a.suggestion_id, now_ts=20, status="missing")
    assert downloads.runs_with_missing(conn, pass_no=1) == [1]
    assert downloads.runs_with_missing(conn, pass_no=2) == []
