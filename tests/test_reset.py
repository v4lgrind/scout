from scout.db import kv_get, kv_set
from scout.reset import reset_recommendations
from scout.settings import Settings, save_settings


def fill(conn):
    conn.execute(
        "INSERT INTO listens (id, listened_at, artist_credit, track_name, title_norm) "
        "VALUES (1, 100, 'A', 'Song', 'song')"
    )
    conn.execute("INSERT INTO listen_artists (listen_id, name, name_norm) VALUES (1, 'A', 'a')")
    conn.execute("INSERT INTO mb_cache (key, fetched_at, body) VALUES ('k', 1, '{}')")
    conn.execute("INSERT INTO runs (id, trigger, started_at, status) VALUES (1, 'manual', 1, 'success')")
    conn.execute(
        "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, "
        "recording_mbid, reason, confidence, source, verdict) "
        "VALUES (1, 'new', 'S', 'B', 'b-mbid', 'T', 'r-mbid', 'why', 'high', 'llm', 'failure')"
    )
    conn.execute(
        "INSERT INTO rejections (run_id, round, category, seed, artist, titles, reason) "
        "VALUES (1, 1, 'new', 'S', 'C', '[]', 'known_artist')"
    )
    conn.execute("INSERT INTO seeds_used (run_id, used_at, name_norm) VALUES (1, 1, 's')")
    conn.execute("INSERT INTO downloads (suggestion_id, status, updated_at) VALUES (1, 'done', 1)")
    conn.commit()
    kv_set(conn, "playlist_mbid", "pl-1")
    save_settings(conn, Settings.load(conn, {}), {"listenbrainz_user": "alice"})


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_reset_clears_recommendations_and_keeps_everything_else(conn):
    fill(conn)

    counts = reset_recommendations(conn)

    assert counts == {"runs": 1, "suggestions": 1, "rejections": 1, "seeds_used": 1}
    for table in ("runs", "suggestions", "rejections", "seeds_used", "downloads"):
        assert count(conn, table) == 0
    for table in ("listens", "listen_artists", "mb_cache"):
        assert count(conn, table) == 1
    assert kv_get(conn, "playlist_mbid") == "pl-1"
    assert Settings.load(conn, {}).get("listenbrainz_user") == "alice"


def test_reset_on_empty_database_reports_zero(conn):
    assert reset_recommendations(conn) == {"runs": 0, "suggestions": 0, "rejections": 0, "seeds_used": 0}


def test_reset_forgets_an_interrupted_download_pass(conn):
    conn.execute("INSERT INTO kv (key, value) VALUES ('download_pass', '{}')")
    conn.commit()
    reset_recommendations(conn)
    assert conn.execute("SELECT count(*) FROM kv WHERE key = 'download_pass'").fetchone()[0] == 0
