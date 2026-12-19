from scout.db import connect, kv_get, kv_set, migrate


def test_migrate_is_idempotent(conn):
    migrate(conn)
    migrate(conn)
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"listens", "runs", "suggestions", "kv"} <= names


def test_kv_roundtrip(conn):
    assert kv_get(conn, "x") is None
    assert kv_get(conn, "x", "d") == "d"
    kv_set(conn, "x", "1")
    assert kv_get(conn, "x") == "1"
    kv_set(conn, "x", "2")
    assert kv_get(conn, "x") == "2"


def _legacy_db(tmp_path):
    """A version-0 database holding values normalized by the ASCII-only rules."""
    c = connect(tmp_path / "legacy.db")
    migrate(c)
    c.execute("PRAGMA user_version = 0")
    c.execute("INSERT INTO runs (id, trigger, started_at) VALUES (1, 'manual', 0)")
    c.executemany(
        "INSERT INTO listens (id, listened_at, artist_credit, track_name, title_norm) "
        "VALUES (?, ?, ?, ?, ?)",
        [(1, 1, "Кино", "Группа крови", ""), (2, 2, "The Beatles", "Help! - 2009 Remaster", "help")],
    )
    c.executemany(
        "INSERT INTO listen_artists (listen_id, artist_mbid, name, name_norm) VALUES (?, ?, ?, ?)",
        [(1, None, "Кино", ""), (2, None, "The Beatles", "beatles")],
    )
    c.executemany(
        "INSERT INTO seeds_used (run_id, used_at, name_norm) VALUES (1, 0, ?)",
        [("",), ("beatles",)],
    )
    c.commit()
    return c


def test_migration_renormalizes_stored_names(tmp_path):
    c = _legacy_db(tmp_path)
    migrate(c)
    assert c.execute("PRAGMA user_version").fetchone()[0] >= 1
    titles = [r[0] for r in c.execute("SELECT title_norm FROM listens ORDER BY id")]
    assert titles == ["группа крови", "help"]
    names = [r[0] for r in c.execute("SELECT name_norm FROM listen_artists ORDER BY listen_id")]
    assert names == ["кино", "beatles"]
    seeds = [r[0] for r in c.execute("SELECT name_norm FROM seeds_used")]
    assert seeds == ["beatles"]
    c.close()


def test_migration_runs_once(tmp_path):
    c = _legacy_db(tmp_path)
    migrate(c)
    c.execute("UPDATE listen_artists SET name_norm = 'manual' WHERE listen_id = 1")
    c.commit()
    migrate(c)
    assert c.execute("SELECT name_norm FROM listen_artists WHERE listen_id = 1").fetchone()[0] == "manual"
    c.close()


def test_migration_renames_the_discoveries_setting_and_drops_explo_ones(tmp_path):
    c = connect(tmp_path / "v1.db")
    migrate(c)
    c.execute("PRAGMA user_version = 1")
    c.executemany("INSERT INTO settings (key, value) VALUES (?, ?)", [
        ("jellyfin_explo_path", "/media/discoveries/"), ("explo_fetch_day", "mon"), ("explo_fetch_time", "04:00")])
    c.commit()
    migrate(c)
    assert dict(c.execute("SELECT key, value FROM settings").fetchall()) == {"discoveries_path": "/media/discoveries/"}
    c.close()
