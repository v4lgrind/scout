import itertools
import json
import random
from datetime import UTC, datetime

from fakes import FakeLB, FakeLLM, FakeMB
from music_recommander.db import kv_get, kv_set
from music_recommander.history import sync_history
from music_recommander.library import JellyfinLibrary, LibraryUnavailable
from music_recommander.listenbrainz import ListenBrainzUnavailable
from music_recommander.llm import LLMError
from music_recommander.models import LibTrack, Listen, Recommendation, TitleHint
from music_recommander.musicbrainz import ArtistCandidate, RecordingCandidate
from music_recommander.pipeline import Deps, build_deps, create_run, fail_stale_runs, run_generation
from music_recommander.prompting import load_prompts
from music_recommander.settings import Settings

NOW = datetime(2026, 11, 29, 20, 0, tzinfo=UTC)  # Sunday 21:00 Europe/Paris
NOW_TS = int(NOW.timestamp())
DAY = 86400
ENV = {"LISTENBRAINZ_USER": "me", "LISTENBRAINZ_TOKEN": "tok", "LLM_MODEL": "model"}

# 200 listens over 20 artists, all within the last 90 days.
LISTENS = [
    Listen(NOW_TS - (i * 10 + j + 1) * 3600, f"Artist {i}", f"Track {j}", f"a{i}:t{j}", ((f"a{i}", f"Artist {i}"),))
    for i in range(20)
    for j in range(10)
]


def build_mb() -> FakeMB:
    people = [(f"n{i}", f"New {i}") for i in range(300)] + [(f"a{i}", f"Artist {i}") for i in range(20)]
    artists = {name: [ArtistCandidate(mbid, name, 100, None, None, None, ())] for mbid, name in people}
    recordings = {
        (mbid, title): [RecordingCandidate(f"{mbid}:{title}", title, 100, (mbid,), ())]
        for mbid, _ in people
        for title in ("Song", "Unplayed")
    }
    return FakeMB(artists=artists, recordings=recordings)


def responder():
    counter = itertools.count()

    def respond(system: str, user: str) -> list[Recommendation]:
        if "could not be used" in user:
            return []
        if "SEEDS: " in user:
            line = next(x for x in user.splitlines() if x.startswith("SEEDS: "))
            seeds = line.removeprefix("SEEDS: ").split(", ")
            return [
                Recommendation(seed=s, artist=f"New {next(counter)}", titles=[TitleHint(title="Song")])
                for s in seeds
                for _ in range(3)
            ]
        names = [x[2:].split(" — already played")[0] for x in user.splitlines() if x.startswith("- ")]
        return [Recommendation(seed=n, artist=n, titles=[TitleHint(title="Unplayed")]) for n in names]

    return respond


class FakeLibrary:
    explo_path = "/music/explo/"

    def __init__(self, tracks: list[LibTrack] | None = None, error: Exception | None = None):
        self._tracks = tracks or []
        self._error = error

    def tracks(self) -> list[LibTrack]:
        if self._error is not None:
            raise self._error
        return self._tracks


def make_deps(conn, lb=None, llm=None, library=None) -> Deps:
    return Deps(
        conn=conn,
        settings=Settings.load(conn, ENV),
        lb=lb if lb is not None else FakeLB(listens=LISTENS),
        mb=build_mb(),
        llm=llm if llm is not None else FakeLLM(responder()),
        library=library,
        prompts=load_prompts(),
        now=lambda: NOW,
        rng=random.Random(0),
    )


def run_row(conn, run_id):
    return conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()


def count(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


def test_pipeline_end_to_end_success(conn):
    deps = make_deps(conn)

    result = run_generation(deps, "manual")

    assert (result.status, result.tracks, result.error) == ("success", 50, None)
    assert result.playlist_mbid == "playlist-1" and result.recreated is False
    row = run_row(conn, result.run_id)
    assert (row["status"], row["stage"], row["trigger"]) == ("success", "done", "manual")
    assert row["finished_at"] == NOW_TS
    assert (row["model"], row["prompt_version"]) == ("fake-model", "v1")
    stats = json.loads(row["stats"])
    assert stats["proposals"] == 17 * 3 + 13
    assert stats["final_tracks"] == 50
    assert stats["valid_rate"] == round(100 * 50 / 64, 1)
    assert json.loads(row["warnings"]) == []
    assert count(conn, "SELECT COUNT(*) FROM seeds_used WHERE run_id = ? AND used_at = ?", result.run_id, NOW_TS) == 17
    assert count(conn, "SELECT COUNT(*) FROM suggestions WHERE run_id = ? AND published_at = ?", result.run_id, NOW_TS) == 50
    assert [c[0] for c in deps.lb.write_calls()] == ["create_playlist"]
    assert len(deps.lb.write_calls()[0][3]) == 50
    assert kv_get(conn, "playlist_mbid") == "playlist-1"


def test_uses_given_run_id(conn):
    run_id = create_run(conn, "manual", 1, NOW_TS)
    assert run_row(conn, run_id)["status"] == "running"

    result = run_generation(make_deps(conn), "manual", run_id=run_id)

    assert result.run_id == run_id
    assert count(conn, "SELECT COUNT(*) FROM runs") == 1
    assert run_row(conn, run_id)["status"] == "success"


def test_library_tracks_count_as_known(conn):
    library = FakeLibrary(
        [
            LibTrack("Song", ("New 0",), "/music/lib/new0.flac", None, False),
            LibTrack("Song", ("New 1",), "/music/explo/new1.flac", None, False),
        ]
    )

    result = run_generation(make_deps(conn, library=library), "eval")

    assert result.status == "success"
    rejected = conn.execute("SELECT artist, reason FROM rejections").fetchall()
    assert [(r["artist"], r["reason"]) for r in rejected] == [("New 0", "known_artist")]
    assert count(conn, "SELECT COUNT(*) FROM suggestions WHERE artist_name = 'New 1'") == 1


def test_library_down_skips_verdicts(conn):
    conn.execute("INSERT INTO runs (id, trigger, started_at) VALUES (99, 'scheduled', 0)")
    conn.execute(
        "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, recording_mbid, "
        "reason, confidence, source, published_at) VALUES (99, 'new', 's', 'Old Find', 'old', 'T', 'r', "
        "'why', 'high', 'llm', ?)",
        (NOW_TS - 40 * DAY,),
    )
    conn.commit()
    deps = make_deps(conn, library=FakeLibrary(error=LibraryUnavailable("down")))

    result = run_generation(deps, "manual")

    assert result.status == "success"
    assert result.warnings and "Library unavailable" in result.warnings[0]
    assert json.loads(run_row(conn, result.run_id)["warnings"]) == result.warnings
    verdict = conn.execute("SELECT verdict FROM suggestions WHERE run_id = 99").fetchone()[0]
    assert verdict == "pending"


def test_listenbrainz_down_uses_local_history(conn):
    sync_history(conn, FakeLB(listens=LISTENS), "me")
    lb = FakeLB(listens_error=ListenBrainzUnavailable("down"))

    result = run_generation(make_deps(conn, lb=lb), "eval")

    assert result.status == "success"
    assert result.warnings == ["ListenBrainz unavailable, using local history"]


def test_empty_history_fails_cleanly(conn):
    deps = make_deps(conn, lb=FakeLB(listens=[]))

    result = run_generation(deps, "manual")

    assert (result.status, result.error) == ("failed", "no listening history")
    row = run_row(conn, result.run_id)
    assert (row["status"], row["error"], row["stage"]) == ("failed", "no listening history", "sync")
    assert deps.lb.write_calls() == []


def test_publish_error_marks_run_failed(conn):
    kv_set(conn, "playlist_mbid", "pl")
    lb = FakeLB(listens=LISTENS, playlists={"pl": ["old"]}, write_error=ListenBrainzUnavailable("lb down"))

    result = run_generation(make_deps(conn, lb=lb), "manual")

    assert result.status == "failed"
    assert "lb down" in result.error
    row = run_row(conn, result.run_id)
    assert (row["status"], row["stage"]) == ("failed", "publish")
    assert count(conn, "SELECT COUNT(*) FROM suggestions WHERE published_at IS NOT NULL") == 0


def test_llm_error_marks_run_failed(conn):
    def boom(system, user):
        raise LLMError("LLM request failed: connection refused")

    result = run_generation(make_deps(conn, llm=FakeLLM(boom)), "manual")

    assert (result.status, result.error) == ("failed", "LLM request failed: connection refused")
    assert run_row(conn, result.run_id)["stage"] == "generate"


def test_insufficient_tracks(conn):
    deps = make_deps(conn, llm=FakeLLM(lambda system, user: []))

    result = run_generation(deps, "manual")

    assert result.status == "insufficient"
    assert result.tracks == 0
    assert "minimum 40" in result.error
    assert run_row(conn, result.run_id)["status"] == "insufficient"
    assert deps.lb.write_calls() == []
    assert count(conn, "SELECT COUNT(*) FROM seeds_used") == 0


def test_eval_does_not_publish(conn):
    deps = make_deps(conn)

    result = run_generation(deps, "eval")

    assert (result.status, result.tracks) == ("success", 50)
    assert result.playlist_mbid is None
    assert deps.lb.write_calls() == []
    assert count(conn, "SELECT COUNT(*) FROM seeds_used") == 0
    assert count(conn, "SELECT COUNT(*) FROM suggestions WHERE run_id = ?", result.run_id) == 50
    assert count(conn, "SELECT COUNT(*) FROM suggestions WHERE published_at IS NOT NULL") == 0
    assert run_row(conn, result.run_id)["stage"] == "done"


def test_build_deps(conn):
    deps = build_deps(conn, Settings.load(conn, ENV), model_override="other")
    assert deps.library is None
    assert deps.llm.model == "other"
    assert deps.prompts.version == "v1"
    assert deps.lb._http is deps.mb._http is deps.llm._http
    assert deps.mb._ua == "music-recommander/0.1.0 ( https://github.com/CHANGE-ME/music-recommander )"

    jellyfin = {"JELLYFIN_URL": "http://jf", "JELLYFIN_API_KEY": "k", "JELLYFIN_USER": "me"}
    deps = build_deps(conn, Settings.load(conn, ENV | jellyfin))
    assert isinstance(deps.library, JellyfinLibrary)
    assert deps.llm.model == "model"


def test_build_deps_streams_by_default_and_can_disable(conn):
    assert build_deps(conn, Settings.load(conn, ENV)).llm._stream is True
    assert build_deps(conn, Settings.load(conn, ENV | {"LLM_STREAM": "false"})).llm._stream is False


def test_deps_close_closes_owned_http_client(conn):
    import httpx

    deps = make_deps(conn)
    deps.close()  # no client: no-op
    deps.http = httpx.Client()
    deps.close()
    assert deps.http.is_closed


def test_fail_stale_runs_marks_running_runs_interrupted(conn):
    running = create_run(conn, "scheduled", 1, 100)
    done = create_run(conn, "manual", 1, 50)
    conn.execute("UPDATE runs SET status = 'success', finished_at = 60 WHERE id = ?", (done,))
    conn.commit()

    assert fail_stale_runs(conn, 500) == 1

    row = conn.execute("SELECT status, error, finished_at FROM runs WHERE id = ?", (running,)).fetchone()
    assert tuple(row) == ("failed", "interrupted (process restarted)", 500)
    row = conn.execute("SELECT status, error, finished_at FROM runs WHERE id = ?", (done,)).fetchone()
    assert tuple(row) == ("success", None, 60)
    assert fail_stale_runs(conn, 600) == 0


def _expired_suggestion(conn):
    conn.execute("INSERT INTO runs (id, trigger, started_at, status) VALUES (98, 'manual', 0, 'success')")
    conn.execute(
        "INSERT INTO suggestions (run_id, category, seed, artist_name, artist_mbid, title, recording_mbid, "
        "reason, confidence, source, published_at) VALUES (98, 'new', 's', 'Nobody Heard', 'nh', 'T', 'r', "
        "'why', 'high', 'llm', ?)",
        (NOW_TS - 40 * DAY,),
    )
    conn.commit()


def _verdict_98(conn):
    return conn.execute("SELECT verdict FROM suggestions WHERE run_id = 98").fetchone()[0]


def test_listenbrainz_down_writes_no_timeout_verdicts(conn):
    sync_history(conn, FakeLB(listens=LISTENS), "me")
    _expired_suggestion(conn)
    lb = FakeLB(listens_error=ListenBrainzUnavailable("down"))

    result = run_generation(make_deps(conn, lb=lb), "eval")

    assert result.warnings == ["ListenBrainz unavailable, using local history"]
    assert _verdict_98(conn) == "pending"


def test_listenbrainz_up_writes_timeout_verdicts(conn):
    sync_history(conn, FakeLB(listens=LISTENS), "me")
    _expired_suggestion(conn)

    run_generation(make_deps(conn, lb=FakeLB(listens=LISTENS)), "eval")

    assert _verdict_98(conn) == "failure"


def _prefetch_deps(conn, mb, lb=None):
    deps = make_deps(conn, lb=lb)
    deps.mb = mb
    return deps


def test_prefetch_warms_top_recent_artists(conn):
    from music_recommander.pipeline import prefetch

    mb = build_mb()
    deps = _prefetch_deps(conn, mb)

    counts = prefetch(deps, recent_limit=3)

    assert counts == {"synced": len(LISTENS), "artists": 3, "errors": 0, "purged": 0}
    assert [c[0] for c in mb.calls].count("search_artists") == 3
    assert [c[0] for c in mb.calls].count("browse_recordings") == 3


def test_prefetch_purges_expired_cache(conn):
    from music_recommander.mbcache import MBCache
    from music_recommander.pipeline import prefetch

    conn.execute("INSERT INTO mb_cache VALUES ('old', 0, '{}')")
    conn.commit()
    deps = _prefetch_deps(conn, build_mb())
    deps.cache = MBCache(conn)
    assert prefetch(deps, recent_limit=1)["purged"] == 1
    assert MBCache(conn).get("old") is None


class _FlakyMB:
    def __init__(self, fail_names):
        self.fail = fail_names
        self.names = []

    def search_artists(self, name, limit=10):
        from music_recommander.musicbrainz import MusicBrainzUnavailable

        self.names.append(name)
        if self.fail(name):
            raise MusicBrainzUnavailable("busy")
        return []

    def browse_recordings(self, mbid, limit=100):
        return []


def test_prefetch_continues_after_error(conn):
    from music_recommander.pipeline import prefetch

    mb = _FlakyMB(lambda name: name == "Artist 1")
    counts = prefetch(_prefetch_deps(conn, mb), recent_limit=5)
    assert len(mb.names) == 5
    assert (counts["artists"], counts["errors"]) == (4, 1)


def test_prefetch_stops_after_five_consecutive_errors(conn):
    from music_recommander.pipeline import prefetch

    mb = _FlakyMB(lambda name: True)
    counts = prefetch(_prefetch_deps(conn, mb), recent_limit=20)
    assert len(mb.names) == 5
    assert (counts["artists"], counts["errors"]) == (0, 5)


def test_prefetch_nonconsecutive_errors_do_not_stop(conn):
    from music_recommander.pipeline import prefetch

    mb = _FlakyMB(lambda name: int(name.split()[1]) % 2 == 0)
    counts = prefetch(_prefetch_deps(conn, mb), recent_limit=20)
    assert len(mb.names) == 20
    assert counts["errors"] == 10


def test_prefetch_survives_listenbrainz_failure(conn):
    from music_recommander.listenbrainz import ListenBrainzUnavailable
    from music_recommander.pipeline import prefetch

    sync_history(conn, FakeLB(listens=LISTENS), "me")  # local history exists; only the sync fails
    mb = build_mb()
    deps = _prefetch_deps(conn, mb, lb=FakeLB(listens_error=ListenBrainzUnavailable("down")))

    counts = prefetch(deps, recent_limit=2)

    assert counts["synced"] == 0 and counts["artists"] == 2


def test_musicbrainz_outage_keeps_partial_stats(conn):
    from music_recommander.musicbrainz import MusicBrainzUnavailable

    class DownMB:
        def __getattr__(self, name):
            def call(*a, **kw):
                raise MusicBrainzUnavailable("busy")

            return call

    deps = make_deps(conn)
    deps.mb = DownMB()
    result = run_generation(deps, "eval", publish=False)

    assert result.status == "failed" and "busy" in result.error
    assert result.stats.proposals > 0 and result.stats.mb_unavailable == 3
    stats = json.loads(run_row(conn, result.run_id)["stats"])
    assert stats["proposals"] > 0 and stats["mb_unavailable"] == 3


def test_excluded_names_keep_recent_suggestions_first_and_dedupe():
    from music_recommander.pipeline import MAX_EXCLUDED, _excluded_names

    known = [f"Artist {i}" for i in range(MAX_EXCLUDED + 50)]
    names = _excluded_names(known, {"Suggested B", "suggested  a", "Artist 3"})
    assert len(names) == MAX_EXCLUDED
    assert names[:3] == ["Artist 3", "Suggested B", "suggested  a"]  # sorted, before the known artists
    assert names.count("Artist 3") == 1

