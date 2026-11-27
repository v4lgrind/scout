import httpx
import pytest
import respx

from music_recommander.musicbrainz import (
    MusicBrainzClient,
    MusicBrainzUnavailable,
    lucene_escape,
)

BASE = "https://musicbrainz.org/ws/2"
BUSY = {"error": "The MusicBrainz web server is currently busy. Please try again later."}


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s


def make(ft=None, ua="test-agent/1 ( https://example.invalid )"):
    ft = ft or FakeTime()
    client = MusicBrainzClient(httpx.Client(), ua, clock=ft.clock, sleep=ft.sleep)
    return client, ft


ARTIST = {
    "artists": [
        {
            "id": "a1",
            "name": "Björk",
            "score": 100,
            "country": "IS",
            "life-span": {"begin": "1994-08", "end": None},
            "aliases": [{"name": "Bjork"}, {"name": "Björk Guðmundsdóttir"}],
        },
        {"id": "a2", "name": "Other", "score": 40},
    ]
}


@respx.mock
def test_user_agent_sent():
    route = respx.get(f"{BASE}/artist").respond(200, json={"artists": []})
    client, _ = make(ua="ua-x/2 ( https://x )")
    client.search_artists("x")
    assert route.calls[0].request.headers["User-Agent"] == "ua-x/2 ( https://x )"


@respx.mock
def test_rate_limit_spacing():
    respx.get(f"{BASE}/artist").respond(200, json={"artists": []})
    client, ft = make()
    client.search_artists("a")
    assert ft.sleeps == []
    client.search_artists("b")
    assert ft.sleeps == [pytest.approx(1.0)]


@respx.mock
def test_503_then_success():
    respx.get(f"{BASE}/artist").mock(
        side_effect=[httpx.Response(503, json=BUSY), httpx.Response(200, json=ARTIST)]
    )
    client, ft = make()
    assert [c.mbid for c in client.search_artists("Bjork")] == ["a1", "a2"]
    assert ft.sleeps == [2]


@respx.mock
def test_transport_error_then_success():
    respx.get(f"{BASE}/artist").mock(
        side_effect=[httpx.ConnectError("boom"), httpx.Response(200, json=ARTIST)]
    )
    client, ft = make()
    assert len(client.search_artists("Bjork")) == 2
    assert ft.sleeps == [2]


@respx.mock
def test_persistent_503_raises():
    route = respx.get(f"{BASE}/artist").respond(503, json=BUSY)
    client, ft = make()
    with pytest.raises(MusicBrainzUnavailable):
        client.search_artists("x")
    assert ft.sleeps == [2, 4, 8, 16, 30, 30, 30, 60, 60, 60]
    assert route.call_count == 11


@respx.mock
def test_other_error_raises_immediately():
    route = respx.get(f"{BASE}/artist").respond(400, json={"error": "bad"})
    client, ft = make()
    with pytest.raises(MusicBrainzUnavailable, match="400"):
        client.search_artists("x")
    assert route.call_count == 1
    assert ft.sleeps == []


@respx.mock
def test_query_escaping():
    route = respx.get(f"{BASE}/artist").respond(200, json={"artists": []})
    client, _ = make()
    client.search_artists("AC/DC", limit=5)
    params = route.calls[0].request.url.params
    assert params["query"] == 'artist:"AC\\/DC"'
    assert params["fmt"] == "json"
    assert params["limit"] == "5"


def test_lucene_escape_all_specials():
    assert lucene_escape("a+b-c!d(e)f{g}h[i]j^k\"l~m*n?o:p\\q/r") == (
        'a\\+b\\-c\\!d\\(e\\)f\\{g\\}h\\[i\\]j\\^k\\"l\\~m\\*n\\?o\\:p\\\\q\\/r'
    )
    assert lucene_escape("a && b || c") == "a \\&& b \\|| c"


@respx.mock
def test_parse_artist_candidate():
    respx.get(f"{BASE}/artist").respond(200, json=ARTIST)
    client, _ = make()
    first, second = client.search_artists("Bjork")
    assert first.mbid == "a1"
    assert first.name == "Björk"
    assert first.score == 100
    assert first.country == "IS"
    assert first.begin_year == 1994
    assert first.end_year is None
    assert first.aliases == ("Bjork", "Björk Guðmundsdóttir")
    assert second.country is None
    assert second.begin_year is None
    assert second.aliases == ()


RECORDINGS = {
    "recordings": [
        {
            "id": "r1",
            "title": "Hyperballad",
            "score": 97,
            "artist-credit": [
                {"artist": {"id": "a1", "name": "Björk"}, "name": "Björk", "joinphrase": " & "},
                {"artist": {"id": "a9", "name": "X"}, "name": "X"},
            ],
            "releases": [{"title": "Post"}, {"title": "Debut"}],
        }
    ]
}


@respx.mock
def test_search_recordings():
    route = respx.get(f"{BASE}/recording").respond(200, json=RECORDINGS)
    client, _ = make()
    [rec] = client.search_recordings("a1", 'Hyper"ballad')
    params = route.calls[0].request.url.params
    assert params["query"] == 'recording:"Hyper\\"ballad" AND arid:a1'
    assert rec.mbid == "r1"
    assert rec.title == "Hyperballad"
    assert rec.score == 97
    assert rec.artist_mbids == ("a1", "a9")
    assert rec.release_titles == ("Post", "Debut")


@respx.mock
def test_browse_recordings_defaults_score_100():
    payload = {"recordings": [{"id": "r2", "title": "T", "artist-credit": []}]}
    route = respx.get(f"{BASE}/recording").respond(200, json=payload)
    client, _ = make()
    [rec] = client.browse_recordings("a1")
    params = route.calls[0].request.url.params
    assert params["artist"] == "a1"
    assert params["limit"] == "100"
    assert params["inc"] == "artist-credits"
    assert params["fmt"] == "json"
    assert rec.score == 100
    assert rec.artist_mbids == ()
    assert rec.release_titles == ()


def _cached(conn):
    from music_recommander.mbcache import MBCache

    ft = FakeTime()
    cache = MBCache(conn, now=lambda: 5000.0)
    client = MusicBrainzClient(
        httpx.Client(), "ua/1", clock=ft.clock, sleep=ft.sleep, cache=cache
    )
    return client, ft


@respx.mock
def test_cache_hit_skips_http_and_rate_limit(conn):
    route = respx.get(f"{BASE}/artist").mock(return_value=httpx.Response(200, json=ARTIST))
    client, ft = _cached(conn)

    first = client.search_artists("Björk")
    ft.sleeps.clear()
    second = client.search_artists("Björk")

    assert route.call_count == 1
    assert second == first
    assert ft.sleeps == []


@respx.mock
def test_cache_errors_not_cached(conn):
    route = respx.get(f"{BASE}/artist").mock(return_value=httpx.Response(404, text="nope"))
    client, _ = _cached(conn)
    for _ in range(2):
        with pytest.raises(MusicBrainzUnavailable):
            client.search_artists("X")
    assert route.call_count == 2
    assert conn.execute("SELECT COUNT(*) FROM mb_cache").fetchone()[0] == 0


@respx.mock
def test_cache_busy_then_ok_stores_result(conn):
    route = respx.get(f"{BASE}/artist").mock(
        side_effect=[httpx.Response(503, json=BUSY), httpx.Response(200, json=ARTIST)]
    )
    client, _ = _cached(conn)
    client.search_artists("Björk")
    client.search_artists("Björk")
    assert route.call_count == 2


@respx.mock
def test_cache_keys_depend_on_params(conn):
    route = respx.get(f"{BASE}/artist").mock(return_value=httpx.Response(200, json=ARTIST))
    client, _ = _cached(conn)
    client.search_artists("A")
    client.search_artists("B")
    client.search_artists("A", limit=5)
    assert route.call_count == 3
    assert conn.execute("SELECT COUNT(*) FROM mb_cache").fetchone()[0] == 3
