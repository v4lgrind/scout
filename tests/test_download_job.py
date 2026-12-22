import pytest

import test_pipeline
from scout import downloads
from scout.db import connect, migrate
from scout.download_job import INDEX_WAIT_S, _own_connection, run
from scout.library import JellyfinLibrary
from scout.models import LibTrack


def test_the_job_gets_its_own_connection_to_a_database_file(tmp_path):
    shared = connect(tmp_path / "scout.db")
    migrate(shared)
    own = _own_connection(shared)
    try:
        assert own is not shared
        own.execute("INSERT INTO kv (key, value) VALUES ('k', 'v')")
        own.commit()
        assert shared.execute("SELECT value FROM kv WHERE key = 'k'").fetchone()[0] == "v"
    finally:
        own.close()
        shared.close()


def test_an_in_memory_database_is_shared():
    shared = connect(":memory:")
    assert _own_connection(shared) is shared




class FakeJellyfin(JellyfinLibrary):
    def __init__(self, indexed_after):
        self.scans, self.playlists, self.calls = 0, [], 0
        self.indexed_after = indexed_after  # path -> number of track listings before it shows up

    def refresh(self):
        self.scans += 1

    def tracks(self):
        self.calls += 1
        return [LibTrack("t", ("a",), p, None, False, item_id=f"id-{p}")
                for p, after in self.indexed_after.items() if self.calls > after]

    def replace_playlist(self, name, ids):
        self.playlists.append((name, ids))
        return "pl"


class FakePass:
    def __init__(self, conn, paths):
        self.conn, self.paths = conn, paths

    def run_pass(self, run_id, pass_no):
        for (row, path) in zip(downloads.unfinished(self.conn), self.paths, strict=False):
            downloads.update(self.conn, row.suggestion_id, 1, status="done", path=path)
        return downloads.summary(self.conn, run_id)


def deps_with_run(conn, library, n=3):
    conn.execute("INSERT INTO runs (id, trigger, started_at, status) VALUES (1, 'manual', 1, 'success')")
    for i in range(n):
        conn.execute(
            "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, recording_mbid, "
            "reason, confidence, source) VALUES (1, 'new', 's', 'A', 'a', ?, ?, 'r', 'high', 'llm')", (f"T{i}", f"r{i}"))
    conn.commit()
    downloads.queue(conn, 1, 0)
    deps = test_pipeline.make_deps(conn)
    deps.library = library
    return deps


def test_downloaded_tracks_fill_the_playlist_once_jellyfin_has_indexed_them(conn):
    library = FakeJellyfin({"/d/a.flac": 0, "/d/b.flac": 2})
    deps = deps_with_run(conn, library)
    waits = []
    result = run(deps, 1, 1, sleep=waits.append, downloader=FakePass(conn, ["/d/a.flac", "/d/b.flac"]))
    assert (result.done, result.total, result.in_jellyfin) == (2, 3, 2)
    assert library.scans == 1 and library.playlists == [("Scout", ["id-/d/a.flac", "id-/d/b.flac"])]
    assert len(waits) == 2


def test_jellyfin_slow_to_index_gets_the_tracks_it_knows_after_the_wait(conn):
    library = FakeJellyfin({"/d/a.flac": 0, "/d/b.flac": 10_000})
    deps = deps_with_run(conn, library)
    waits = []
    result = run(deps, 1, 1, sleep=waits.append, downloader=FakePass(conn, ["/d/a.flac", "/d/b.flac"]))
    assert result.in_jellyfin == 1 and sum(waits) == INDEX_WAIT_S


def test_night_pass_of_an_older_run_leaves_the_playlist(conn):
    library = FakeJellyfin({"/d/a.flac": 0})
    deps = deps_with_run(conn, library)
    run(deps, 1, 2, update_playlist=False, sleep=lambda s: None, downloader=FakePass(conn, ["/d/a.flac"]))
    assert library.scans == 0 and library.playlists == []


def test_a_missing_slskd_folder_stops_the_pass_before_any_download(conn):
    import pytest

    deps = deps_with_run(conn, None)
    deps.settings = deps.settings.__class__.load(conn, {"SLSKD_DOWNLOADS_PATH": "/nowhere/slskd",
                                                       "SLSKD_URL": "http://slskd", "SLSKD_API_KEY": "k"})
    with pytest.raises(FileNotFoundError, match="not mounted"):
        run(deps, 1, 1, sleep=lambda s: None)


def cover_client(reply):
    import httpx

    return httpx.Client(transport=httpx.MockTransport(reply))


def test_a_cover_is_fetched_through_redirects_and_only_if_it_is_an_image():
    import httpx

    from scout.download_job import fetch_cover

    def reply(request):
        if request.url.host == "coverartarchive.org":
            return httpx.Response(307, headers={"Location": "https://archive.org/x.jpg"})
        return httpx.Response(200, content=b"jpeg", headers={"Content-Type": "image/jpeg"})

    url = "https://coverartarchive.org/release/r/1-500.jpg"
    assert fetch_cover(cover_client(reply), url) == b"jpeg"
    assert fetch_cover(cover_client(lambda r: httpx.Response(404)), url) is None
    page = httpx.Response(200, content=b"<html>", headers={"Content-Type": "text/html"})
    assert fetch_cover(cover_client(lambda r: page), url) is None

    def down(request):
        raise httpx.ConnectError("down")

    assert fetch_cover(cover_client(down), url) is None


class Recordings:
    def __init__(self, fail=False):
        self.fail, self.asked = fail, []

    def recording_info(self, mbids):
        from scout.listenbrainz import RecordingInfo

        self.asked.append(mbids)
        if self.fail:
            raise RuntimeError("ListenBrainz down")
        return {m: RecordingInfo(100, "Album", album_artist="A", year=2001, release_mbid="rel") for m in mbids}


def test_tracks_filed_by_an_older_version_get_the_missing_tags_once(conn, tmp_path):
    import mutagen

    from scout.download_job import complete_tags
    from test_tags import minimal_flac

    library = FakeJellyfin({})
    deps = deps_with_run(conn, library)
    path = minimal_flac(tmp_path / "a.flac")
    downloads.update(conn, 1, 1, status="done", path=str(path))
    downloads.update(conn, 2, 1, status="done", path=str(tmp_path / "moved-to-the-library.flac"))
    deps.lb = Recordings(fail=True)
    with pytest.raises(RuntimeError):
        complete_tags(deps)  # tried again at the next start

    deps.lb = Recordings()
    assert complete_tags(deps) == 1
    tags = mutagen.File(path)
    assert tags["albumartist"] == ["A"] and tags["date"] == ["2001"] and tags["title"] == ["T0"]
    assert deps.lb.asked == [["r0"]] and library.scans == 1
    assert complete_tags(deps) == 0 and len(deps.lb.asked) == 1 and library.scans == 1
