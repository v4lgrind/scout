from music_recommander.db import kv_get, kv_set, migrate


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
