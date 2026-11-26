from music_recommander.history import (
    KnownSets,
    artist_listen_count,
    known_artists,
    latest_listen_ts,
    played_keys,
    played_titles,
    recording_listen_count,
    sync_history,
    top_artists,
)
from music_recommander.models import ArtistCount, Listen


def L(ts, artist="A", track="T", mbid=None, rec=None):
    return Listen(ts, artist, track, rec, ((mbid, artist),))


class FakeLB:
    def __init__(self, listens):
        self.listens = sorted(listens, key=lambda x: -x.listened_at)
        self.calls = []

    def get_listens(self, user, max_ts=None, count=1000):
        self.calls.append(max_ts)
        rows = [x for x in self.listens if max_ts is None or x.listened_at < max_ts]
        return rows[:count]


class PagedLB(FakeLB):
    def get_listens(self, user, max_ts=None, count=3):
        return super().get_listens(user, max_ts, 3)


def test_full_then_incremental_sync(conn):
    listens = [L(i, track=f"t{i}") for i in (100, 90, 80, 70, 60)]
    lb = PagedLB(listens)
    assert latest_listen_ts(conn) is None
    assert sync_history(conn, lb, "u") == 5
    assert lb.calls == [None, 80, 60]
    assert latest_listen_ts(conn) == 100
    lb2 = PagedLB(listens + [L(110, track="new")])
    assert sync_history(conn, lb2, "u") == 1
    assert lb2.calls == [None]
    assert conn.execute("SELECT COUNT(*) FROM listen_artists").fetchone()[0] == 6


def test_known_artists_by_mbid_and_name(conn):
    lb = FakeLB(
        [
            Listen(1, "Sigur Rós", "x", None, (("m1", "Sigur Rós"),)),
            Listen(2, "The Beatles", "y", None, ((None, "The Beatles"),)),
        ]
    )
    sync_history(conn, lb, "u")
    k = known_artists(conn)
    assert isinstance(k, KnownSets)
    assert k.contains("m1", "x")
    assert k.contains(None, "sigur ros")
    assert k.contains(None, "Beatles")
    assert not k.contains("zz", "Muse")


def test_top_artists_window(conn):
    listens = [L(i, "A", f"a{i}", "ma") for i in (1, 2, 3)]
    listens += [L(i, "B", f"b{i}") for i in (100, 101)]
    sync_history(conn, FakeLB(listens), "u")
    assert top_artists(conn, since_ts=50, limit=5) == [ArtistCount("B", None, 2)]
    assert top_artists(conn, since_ts=None, limit=5)[0] == ArtistCount("A", "ma", 3)
    assert top_artists(conn, since_ts=None, limit=1) == [ArtistCount("A", "ma", 3)]


def test_played_titles_and_keys(conn):
    listens = [
        L(1, "A", "one", "ma", "r1"),
        L(2, "A", "one", "ma", "r1"),
        L(3, "A", "two (Remastered)", None),
        L(4, "B", "other"),
    ]
    sync_history(conn, FakeLB(listens), "u")
    assert played_titles(conn, ArtistCount("A", "ma", 3)) == ["one", "two (Remastered)"]
    assert played_titles(conn, ArtistCount("a", None, 3), limit=1) == ["one"]
    assert played_keys(conn, "ma", "A") == ({"r1"}, {"one", "two"})


def test_played_keys_and_counts(conn):
    listens = [
        L(10, "Radiohead", "Karma Police (Remastered)", "mr", None),
        L(20, "Radiohead", "Creep", "mr", "rec1"),
        L(30, "Other", "Creep", None, "rec1"),
    ]
    sync_history(conn, FakeLB(listens), "u")
    assert recording_listen_count(conn, "rec1", "Nobody", "zzz", 0, 100) == 2
    assert recording_listen_count(conn, None, "Radiohead", "Karma Police", 0, 100) == 1
    assert recording_listen_count(conn, None, "Radiohead", "Karma Police", 0, 10) == 0
    assert recording_listen_count(conn, None, "Radiohead", "Karma Police", 10, 11) == 1
    assert artist_listen_count(conn, "mr", "x", 0, 100) == 2
    assert artist_listen_count(conn, None, "radiohead", 0, 20) == 1


class FlakyLB(PagedLB):
    def __init__(self, listens, fail_on_call):
        super().__init__(listens)
        self.fail_on_call = fail_on_call

    def get_listens(self, user, max_ts=None, count=3):
        if len(self.calls) + 1 == self.fail_on_call:
            self.calls.append(max_ts)
            raise RuntimeError("boom")
        return super().get_listens(user, max_ts, count)


def test_interrupted_first_sync_resumes_backfill(conn):
    from music_recommander.db import kv_get

    listens = [L(i, track=f"t{i}") for i in (100, 90, 80, 70, 60, 50, 40)]
    try:
        sync_history(conn, FlakyLB(listens, fail_on_call=2), "u")
    except RuntimeError:
        pass
    assert kv_get(conn, "history_backfill_complete") is None
    lb = PagedLB(listens)
    assert sync_history(conn, lb, "u") == 4
    assert lb.calls == [None, 80, 50, 40]
    assert kv_get(conn, "history_backfill_complete") == "1"


def test_backfill_flag_set_after_full_first_sync(conn):
    from music_recommander.db import kv_get

    listens = [L(i, track=f"t{i}") for i in (100, 90, 80, 70)]
    assert sync_history(conn, PagedLB(listens), "u") == 4
    assert kv_get(conn, "history_backfill_complete") == "1"
    lb = PagedLB(listens)
    assert sync_history(conn, lb, "u") == 0
    assert lb.calls == [None]


def test_non_latin_mbidless_artists_stay_distinct(conn):
    lb = FakeLB(
        [
            Listen(1, "Кино", "Группа крови", None, ((None, "Кино"),)),
            Listen(2, "Кино", "Кукушка", None, ((None, "Кино"),)),
            Listen(3, "宇多田ヒカル", "First Love", None, ((None, "宇多田ヒカル"),)),
        ]
    )
    sync_history(conn, lb, "u")
    k = known_artists(conn)
    assert k.contains(None, "Кино")
    assert k.contains(None, "宇多田ヒカル")
    assert not k.contains(None, "Аквариум")
    assert not k.contains(None, "椎名林檎")
    assert not k.contains(None, "")
    assert top_artists(conn, None, 10) == [
        ArtistCount("Кино", None, 2),
        ArtistCount("宇多田ヒカル", None, 1),
    ]
    assert artist_listen_count(conn, None, "Аквариум", 0, 100) == 0
    assert artist_listen_count(conn, None, "Кино", 0, 100) == 2
    assert played_titles(conn, ArtistCount("Кино", None, 2)) == ["Группа крови", "Кукушка"]


def test_known_sets_never_match_blank_names():
    k = KnownSets(set(), {""})
    assert not k.contains(None, "")
    assert not k.contains(None, "   ")
