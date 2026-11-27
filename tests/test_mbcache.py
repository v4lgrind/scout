from music_recommander.mbcache import MBCache


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def test_get_miss_hit_and_expiry(conn):
    clock = Clock()
    cache = MBCache(conn, ttl_seconds=100, now=clock)
    assert cache.get("k") is None
    cache.put("k", {"a": 1})
    assert cache.get("k") == {"a": 1}
    clock.t += 100
    assert cache.get("k") == {"a": 1}
    clock.t += 1
    assert cache.get("k") is None


def test_put_upserts(conn):
    clock = Clock()
    cache = MBCache(conn, ttl_seconds=100, now=clock)
    cache.put("k", {"a": 1})
    clock.t += 90
    cache.put("k", {"a": 2})
    clock.t += 90
    assert cache.get("k") == {"a": 2}
    assert conn.execute("SELECT COUNT(*) FROM mb_cache").fetchone()[0] == 1


def test_purge_expired(conn):
    clock = Clock()
    cache = MBCache(conn, ttl_seconds=100, now=clock)
    cache.put("old", {})
    clock.t += 60
    cache.put("new", {})
    clock.t += 60
    assert cache.purge_expired() == 1
    assert cache.get("old") is None and cache.get("new") == {}
    assert cache.purge_expired() == 0
