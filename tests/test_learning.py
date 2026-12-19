from scout.learning import (
    VERDICT_WINDOW,
    evaluate_verdicts,
    load_exclusions,
    recent_successes,
    recently_used_seeds,
    success_artists,
    update_observations,
)
from scout.models import LibTrack
from scout.normalize import norm_name

DAY = 86400
NOW = 1_000_000_000


def add_run(conn):
    cur = conn.execute("INSERT INTO runs (trigger, started_at) VALUES ('manual', 0)")
    return cur.lastrowid


def add_suggestion(conn, category, artist, title, published_at, **cols):
    run_id = cols.pop("run_id", None) or add_run(conn)
    row = {
        "run_id": run_id,
        "category": category,
        "seed": "s",
        "artist_name": artist,
        "artist_mbid": f"mbid-{artist}",
        "title": title,
        "recording_mbid": f"rec-{artist}-{title}",
        "reason": "r",
        "confidence": "high",
        "source": "llm",
        "published_at": published_at,
    }
    row.update(cols)
    keys = ", ".join(row)
    conn.execute(
        f"INSERT INTO suggestions ({keys}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )
    conn.commit()
    return conn.execute("SELECT MAX(id) FROM suggestions").fetchone()[0]


def add_listen(conn, ts, artist, track, rec=None):
    cur = conn.execute(
        "INSERT INTO listens (listened_at, artist_credit, track_name, title_norm, recording_mbid) "
        "VALUES (?, ?, ?, ?, ?)",
        (ts, artist, track, track.lower(), rec),
    )
    conn.execute(
        "INSERT INTO listen_artists (listen_id, artist_mbid, name, name_norm) VALUES (?, ?, ?, ?)",
        (cur.lastrowid, f"mbid-{artist}", artist, norm_name(artist)),
    )
    conn.commit()


def verdict(conn, sid):
    return tuple(
        conn.execute(
            "SELECT verdict, verdict_signal FROM suggestions WHERE id = ?", (sid,)
        ).fetchone()
    )


def test_favorite_after_move_is_success(conn):
    sid = add_suggestion(conn, "new", "Soundgarden", "Black Hole Sun", NOW - DAY)
    lib = [
        LibTrack(
            "Black Hole Sun", ("Soundgarden",), "/music/Soundgarden/x.flac", None, True
        )
    ]
    update_observations(conn, lib, "/music/explo", NOW)
    row = conn.execute("SELECT liked_at, seen_at FROM suggestions").fetchone()
    assert row["liked_at"] == NOW and row["seen_at"] == NOW
    counts = evaluate_verdicts(conn, NOW, True)
    assert counts == {"success": 1, "failure": 0, "void": 0}
    assert verdict(conn, sid) == ("success", "favorite")


def test_explo_match_sets_seen_only(conn):
    add_suggestion(conn, "new", "A", "T", NOW - DAY)
    lib = [LibTrack("T", ("A",), "/music/explo/a.flac", None, False)]
    update_observations(conn, lib, "/music/explo", NOW)
    row = conn.execute("SELECT liked_at, seen_at FROM suggestions").fetchone()
    assert row["liked_at"] is None and row["seen_at"] == NOW


def test_downloaded_by_scout_sets_seen(conn):
    sid = add_suggestion(conn, "new", "A", "T", NOW - DAY)
    other = add_suggestion(conn, "new", "B", "U", NOW - DAY)
    conn.executemany("INSERT INTO downloads (suggestion_id, status, updated_at) VALUES (?, ?, 0)",
                     [(sid, "done"), (other, "missing")])
    update_observations(conn, [], "/discoveries", NOW)
    seen = dict(conn.execute("SELECT id, seen_at FROM suggestions").fetchall())
    assert seen == {sid: NOW, other: None}


def test_three_artist_listens_is_success(conn):
    pub = NOW - 10 * DAY
    sid = add_suggestion(conn, "new", "A", "T", pub)
    add_listen(conn, pub + 1, "A", "x")
    add_listen(conn, pub + 2, "A", "y")
    evaluate_verdicts(conn, NOW, True)
    assert verdict(conn, sid) == ("pending", None)
    add_listen(conn, pub + 3, "A", "z")
    assert evaluate_verdicts(conn, NOW, True)["success"] == 1
    assert verdict(conn, sid) == ("success", "relisten")
    assert conn.execute("SELECT verdict_at FROM suggestions").fetchone()[0] == NOW


def test_known_needs_recording_listens(conn):
    pub = NOW - 10 * DAY
    sid = add_suggestion(conn, "known", "A", "T", pub, recording_mbid="r1")
    for i in range(5):
        add_listen(conn, pub + 1 + i, "A", f"other{i}")
    add_listen(conn, pub + 10, "A", "T", "r1")
    evaluate_verdicts(conn, NOW, True)
    assert verdict(conn, sid) == ("pending", None)
    add_listen(conn, pub + 11, "A", "T", "r1")
    evaluate_verdicts(conn, NOW, True)
    assert verdict(conn, sid) == ("success", "relisten")


def test_timeout_failure_and_never_downloaded_void(conn):
    pub = NOW - VERDICT_WINDOW - DAY
    seen = add_suggestion(conn, "new", "A", "T", pub, seen_at=pub + 5)
    unseen = add_suggestion(conn, "new", "B", "T", pub)
    counts = evaluate_verdicts(conn, NOW, True)
    assert counts == {"success": 0, "failure": 1, "void": 1}
    assert verdict(conn, seen) == ("failure", "timeout")
    assert verdict(conn, unseen) == ("void", "never_downloaded")
    conn.execute("UPDATE suggestions SET verdict='pending', verdict_signal=NULL WHERE id=?", (unseen,))
    evaluate_verdicts(conn, NOW, False)
    assert verdict(conn, unseen) == ("failure", "timeout")


def test_exclusions(conn):
    add_suggestion(conn, "new", "Recent", "T", NOW - 40 * DAY, verdict="failure", verdict_at=NOW - 10 * DAY)
    add_suggestion(conn, "new", "Old", "T", NOW - 90 * DAY, verdict="failure", verdict_at=NOW - 60 * DAY)
    add_suggestion(conn, "new", "Pend", "T", NOW - 5 * DAY)
    add_suggestion(conn, "new", "Stale", "T", NOW - 40 * DAY)
    add_suggestion(conn, "known", "K", "T", NOW - 90 * DAY, verdict="failure", verdict_at=NOW - 80 * DAY, recording_mbid="krec")
    ex = load_exclusions(conn, NOW)
    assert ex.artist_names == {"recent", "pend"}
    assert ex.artist_mbids == {"mbid-Recent", "mbid-Pend"}
    assert ex.recording_mbids == {"krec"}


def test_recently_used_seeds_window(conn):
    run = add_run(conn)
    conn.executemany(
        "INSERT INTO seeds_used (run_id, used_at, name_norm) VALUES (?, ?, ?)",
        [(run, NOW - 20 * DAY, "recent"), (run, NOW - 22 * DAY, "old")],
    )
    assert recently_used_seeds(conn, NOW) == {"recent"}
    assert recently_used_seeds(conn, NOW, weeks=4) == {"recent", "old"}


def test_successes(conn):
    add_suggestion(conn, "new", "A", "T", 1, verdict="success", verdict_at=100)
    add_suggestion(conn, "new", "B", "T", 1, verdict="success", verdict_at=300)
    add_suggestion(conn, "known", "C", "T", 1, verdict="success", verdict_at=200)
    add_suggestion(conn, "new", "A", "U", 1, verdict="success", verdict_at=50)
    assert recent_successes(conn) == ["B", "C", "A"]
    assert recent_successes(conn, limit=1) == ["B"]
    assert sorted(success_artists(conn)) == [("mbid-A", "A"), ("mbid-B", "B")]


def test_exclusions_skip_blank_names(conn):
    add_suggestion(conn, "new", "", "T", NOW - 5 * DAY)
    add_suggestion(conn, "new", "Кино", "T", NOW - 5 * DAY)
    assert load_exclusions(conn, NOW).artist_names == {"кино"}


def test_recently_used_seeds_skip_blank(conn):
    run = add_run(conn)
    conn.executemany(
        "INSERT INTO seeds_used (run_id, used_at, name_norm) VALUES (?, ?, ?)",
        [(run, NOW, ""), (run, NOW, "кино")],
    )
    assert recently_used_seeds(conn, NOW) == {"кино"}


def test_no_timeouts_when_disallowed_but_successes_kept(conn):
    pub = NOW - VERDICT_WINDOW - DAY
    seen = add_suggestion(conn, "new", "A", "T", pub, seen_at=pub + 5)
    unseen = add_suggestion(conn, "new", "B", "T", pub)
    liked = add_suggestion(conn, "new", "C", "T", pub, liked_at=pub + 5)
    relisten = add_suggestion(conn, "new", "D", "T", NOW - DAY)
    for i in range(3):
        add_listen(conn, NOW - DAY + 1 + i, "D", f"x{i}")

    counts = evaluate_verdicts(conn, NOW, True, allow_timeouts=False)

    assert counts == {"success": 2, "failure": 0, "void": 0}
    assert verdict(conn, seen) == ("pending", None)
    assert verdict(conn, unseen) == ("pending", None)
    assert verdict(conn, liked) == ("success", "favorite")
    assert verdict(conn, relisten) == ("success", "relisten")


def test_track_scout_could_not_download_gets_no_verdict_even_without_jellyfin(conn):
    sid = add_suggestion(conn, "new", "A", "T", NOW - VERDICT_WINDOW - DAY)
    conn.execute("INSERT INTO downloads (suggestion_id, status, updated_at) VALUES (?, 'missing', 0)", (sid,))
    evaluate_verdicts(conn, NOW, library_configured=False)
    assert verdict(conn, sid) == ("void", "never_downloaded")
