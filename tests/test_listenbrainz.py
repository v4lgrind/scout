import json

import httpx
import pytest
import respx

from scout.listenbrainz import (
    ListenBrainzClient,
    ListenBrainzError,
    ListenBrainzUnavailable,
    LookupMatch,
    RecordingInfo,
)

BASE = "https://api.listenbrainz.org"
EXT = "https://musicbrainz.org/doc/jspf#playlist"


def make(token="tok"):
    return ListenBrainzClient(httpx.Client(), token, sleep=lambda s: None)


def listens_payload(*items):
    return {"payload": {"listens": list(items)}}


@respx.mock
def test_parse_listen_with_mapping():
    respx.get(f"{BASE}/1/user/bob/listens").respond(
        200,
        json=listens_payload(
            {
                "listened_at": 100,
                "track_metadata": {
                    "artist_name": "A & B",
                    "track_name": "Song",
                    "mbid_mapping": {
                        "recording_mbid": "r1",
                        "artists": [
                            {"artist_mbid": "m1", "artist_credit_name": "A"},
                            {"artist_mbid": "m2", "artist_credit_name": "B"},
                        ],
                    },
                },
            }
        ),
    )
    (listen,) = make().get_listens("bob")
    assert listen.artists == (("m1", "A"), ("m2", "B"))
    assert listen.recording_mbid == "r1"
    assert listen.artist_credit == "A & B"
    assert listen.track_name == "Song"
    assert listen.listened_at == 100


@respx.mock
def test_parse_listen_without_mapping():
    respx.get(f"{BASE}/1/user/bob/listens").respond(
        200,
        json=listens_payload(
            {
                "listened_at": 5,
                "track_metadata": {"artist_name": "Artist", "track_name": "T"},
            }
        ),
    )
    (listen,) = make().get_listens("bob")
    assert listen.artists == ((None, "Artist"),)
    assert listen.recording_mbid is None


@respx.mock
def test_parse_listen_additional_info_single_artist():
    respx.get(f"{BASE}/1/user/bob/listens").respond(
        200,
        json=listens_payload(
            {
                "listened_at": 5,
                "track_metadata": {
                    "artist_name": "Artist",
                    "track_name": "T",
                    "additional_info": {
                        "recording_mbid": "r9",
                        "artist_mbids": ["a9"],
                    },
                },
            }
        ),
    )
    (listen,) = make().get_listens("bob")
    assert listen.artists == (("a9", "Artist"),)
    assert listen.recording_mbid == "r9"


@respx.mock
def test_get_listens_sends_params():
    route = respx.get(f"{BASE}/1/user/bob/listens").respond(
        200, json=listens_payload()
    )
    make().get_listens("bob", max_ts=42, count=10)
    params = route.calls[0].request.url.params
    assert params["count"] == "10"
    assert params["max_ts"] == "42"


@respx.mock
def test_429_then_success():
    route = respx.get(f"{BASE}/1/user/bob/listens").mock(
        side_effect=[
            httpx.Response(429, headers={"X-RateLimit-Reset-In": "1"}),
            httpx.Response(200, json=listens_payload()),
        ]
    )
    assert make().get_listens("bob") == []
    assert route.call_count == 2


@respx.mock
def test_429_sleep_capped():
    slept = []
    respx.get(f"{BASE}/1/user/bob/listens").mock(
        side_effect=[
            httpx.Response(429, headers={"X-RateLimit-Reset-In": "500"}),
            httpx.Response(200, json=listens_payload()),
        ]
    )
    c = ListenBrainzClient(httpx.Client(), None, sleep=slept.append)
    c.get_listens("bob")
    assert slept == [60]


@respx.mock
def test_5xx_exhausted_raises_unavailable():
    slept = []
    route = respx.get(f"{BASE}/1/user/bob/listens").respond(503)
    c = ListenBrainzClient(httpx.Client(), None, sleep=slept.append)
    with pytest.raises(ListenBrainzUnavailable):
        c.get_listens("bob")
    assert route.call_count == 4
    assert slept == [2, 4, 8]


@respx.mock
def test_transport_error_retries():
    route = respx.get(f"{BASE}/1/user/bob/listens").mock(
        side_effect=[httpx.ConnectError("x"), httpx.Response(200, json=listens_payload())]
    )
    assert make().get_listens("bob") == []
    assert route.call_count == 2


@respx.mock
def test_other_4xx_raises_error():
    respx.get(f"{BASE}/1/user/bob/listens").respond(404, text="nope")
    with pytest.raises(ListenBrainzError, match="404") as ei:
        make().get_listens("bob")
    assert not isinstance(ei.value, ListenBrainzUnavailable)


@respx.mock
def test_top_recordings_for_artist():
    respx.get(f"{BASE}/1/popularity/top-recordings-for-artist/a1").respond(
        200,
        json=[
            {"recording_mbid": "r1", "recording_name": "S", "total_listen_count": 7}
        ],
    )
    (rec,) = make().top_recordings_for_artist("a1")
    assert (rec.recording_mbid, rec.title, rec.listen_count) == ("r1", "S", 7)


@respx.mock
def test_validate_token():
    route = respx.get(f"{BASE}/1/validate-token").respond(
        200, json={"valid": True, "user_name": "bob"}
    )
    assert make().validate_token() == "bob"
    assert route.calls[0].request.headers["Authorization"] == "Token tok"


@respx.mock
def test_validate_token_invalid():
    respx.get(f"{BASE}/1/validate-token").respond(200, json={"valid": False})
    assert make().validate_token() is None


def test_write_without_token_raises_without_call():
    with respx.mock:
        with pytest.raises(ListenBrainzError, match="token not configured"):
            make(None).create_playlist("t", "d", ["r1"])
        assert len(respx.calls) == 0


@respx.mock
def test_create_playlist_sends_public_jspf():
    route = respx.post(f"{BASE}/1/playlist/create").respond(
        200, json={"playlist_mbid": "p1"}
    )
    assert make().create_playlist("Title", "Desc", ["r1", "r2"]) == "p1"
    req = route.calls[0].request
    body = json.loads(req.content)
    pl = body["playlist"]
    assert pl["title"] == "Title"
    assert pl["annotation"] == "Desc"
    assert pl["extension"][EXT]["public"] is True
    assert [t["identifier"] for t in pl["track"]] == [
        "https://musicbrainz.org/recording/r1",
        "https://musicbrainz.org/recording/r2",
    ]
    assert req.headers["Authorization"] == "Token tok"


@respx.mock
def test_replace_on_empty_playlist_skips_delete():
    respx.get(f"{BASE}/1/playlist/p1").respond(200, json={"playlist": {"track": []}})
    delete = respx.post(f"{BASE}/1/playlist/p1/item/delete").respond(200, json={})
    add = respx.post(f"{BASE}/1/playlist/p1/item/add").respond(200, json={})
    make().replace_playlist_tracks("p1", ["r1"])
    assert not delete.called
    assert add.call_count == 1
    body = json.loads(add.calls[0].request.content)
    assert body == {
        "playlist": {
            "track": [{"identifier": "https://musicbrainz.org/recording/r1"}]
        }
    }


@respx.mock
def test_replace_adds_new_tracks_then_deletes_old_ones():
    respx.get(f"{BASE}/1/playlist/p1").respond(
        200, json={"playlist": {"track": [{}, {}, {}]}}
    )
    order = []
    delete = respx.post(f"{BASE}/1/playlist/p1/item/delete").mock(
        side_effect=lambda r: order.append("delete") or httpx.Response(200, json={})
    )
    add = respx.post(f"{BASE}/1/playlist/p1/item/add").mock(
        side_effect=lambda r: order.append("add") or httpx.Response(200, json={})
    )
    make().replace_playlist_tracks("p1", ["r1"])
    assert order == ["add", "delete"]
    assert add.called
    # The new tracks were appended after the 3 old ones: remove the old ones from the start.
    assert json.loads(delete.calls[0].request.content) == {"index": 0, "count": 3}


@respx.mock
def test_replace_keeps_old_tracks_when_add_fails():
    respx.get(f"{BASE}/1/playlist/p1").respond(
        200, json={"playlist": {"track": [{}, {}, {}]}}
    )
    delete = respx.post(f"{BASE}/1/playlist/p1/item/delete").respond(200, json={})
    respx.post(f"{BASE}/1/playlist/p1/item/add").respond(400, json={"error": "bad"})
    with pytest.raises(ListenBrainzError):
        make().replace_playlist_tracks("p1", ["r1"])
    assert not delete.called


@respx.mock
def test_track_count_404_is_none():
    respx.get(f"{BASE}/1/playlist/p1").respond(404)
    assert make().playlist_track_count("p1") is None


@respx.mock
def test_track_count():
    respx.get(f"{BASE}/1/playlist/p1").respond(
        200, json={"playlist": {"track": [{}, {}]}}
    )
    assert make().playlist_track_count("p1") == 2


LOOKUP = f"{BASE}/1/metadata/lookup/"


def lookup_hit(i):
    return {
        "artist_credit_name": f"Artist {i}",
        "artist_mbids": [f"a{i}", f"b{i}"],
        "recording_mbid": f"r{i}",
        "recording_name": f"Song {i}",
        "release_mbid": f"rel{i}",
        "release_name": f"Album {i}",
    }


def echo_lookup(request):
    body = json.loads(request.content)
    n = len(body["recordings"])
    start = int(body["recordings"][0]["artist_name"].split()[-1])
    return httpx.Response(200, json=[lookup_hit(start + i) for i in range(n)])


@respx.mock
def test_lookup_recordings_sends_body_and_token():
    route = respx.post(LOOKUP).respond(200, json=[lookup_hit(0)])
    (match,) = make().lookup_recordings([("Artist 0", "Song 0")])
    assert match == LookupMatch(("a0", "b0"), "Artist 0", "r0", "Song 0")
    req = route.calls[0].request
    assert req.headers["Authorization"] == "Token tok"
    assert json.loads(req.content) == {
        "recordings": [{"artist_name": "Artist 0", "recording_name": "Song 0"}]
    }


@respx.mock
def test_lookup_recordings_chunks_of_50():
    route = respx.post(LOOKUP).mock(side_effect=echo_lookup)
    items = [(f"Artist {i}", f"Song {i}") for i in range(120)]
    matches = make().lookup_recordings(items)
    assert route.call_count == 3
    sizes = [len(json.loads(c.request.content)["recordings"]) for c in route.calls]
    assert sizes == [50, 50, 20]
    assert [m.recording_mbid for m in matches] == [f"r{i}" for i in range(120)]


@respx.mock
def test_lookup_recordings_empty_entries_are_misses():
    respx.post(LOOKUP).respond(200, json=[{}, None, lookup_hit(2), {"recording_mbid": ""}])
    items = [(f"Artist {i}", f"Song {i}") for i in range(4)]
    matches = make().lookup_recordings(items)
    assert [m and m.recording_mbid for m in matches] == [None, None, "r2", None]


@respx.mock
def test_lookup_recordings_accepts_wrapped_list_and_short_response():
    respx.post(LOOKUP).respond(200, json={"recordings": [lookup_hit(0)]})
    matches = make().lookup_recordings([("Artist 0", "Song 0"), ("Artist 1", "Song 1")])
    assert [m and m.recording_mbid for m in matches] == ["r0", None]


def test_lookup_recordings_without_token_raises_without_call():
    with respx.mock:
        with pytest.raises(ListenBrainzError, match="token not configured"):
            make(None).lookup_recordings([("A", "S")])
        assert len(respx.calls) == 0


@respx.mock
@pytest.mark.parametrize("status", [401, 403])
def test_lookup_recordings_unauthorized_raises(status):
    route = respx.post(LOOKUP).respond(status, json={"error": "no"})
    with pytest.raises(ListenBrainzError):
        make().lookup_recordings([("A", "S")])
    assert route.call_count == 1


@respx.mock
def test_lookup_recordings_retries_server_errors():
    route = respx.post(LOOKUP).mock(
        side_effect=[httpx.Response(503), httpx.Response(200, json=[lookup_hit(0)])]
    )
    (match,) = make().lookup_recordings([("Artist 0", "Song 0")])
    assert match is not None and route.call_count == 2


@respx.mock
def test_recording_info_reads_length_and_album_in_batches():
    def reply(request):
        mbids = request.url.params["recording_mbids"].split(",")
        assert request.url.params["inc"] == "release" and len(mbids) <= 50
        return httpx.Response(200, json={
            m: {"recording": {"length": 122_400, "name": "Song 2"}, "release": {"name": "Blur"}} for m in mbids
        } | ({"r-none": {"recording": {}}} if "r-none" in mbids else {}))

    route = respx.get(f"{BASE}/1/metadata/recording/").mock(side_effect=reply)
    mbids = [f"r{i}" for i in range(60)] + ["r-none"]
    info = make().recording_info(mbids)
    assert route.call_count == 2
    assert info["r0"] == RecordingInfo(length_s=122, album="Blur")
    assert info["r-none"] == RecordingInfo(length_s=None, album=None)


@respx.mock
def test_recording_info_reads_the_release_and_its_cover():
    respx.get(f"{BASE}/1/metadata/recording/").respond(json={"r1": {
        "recording": {"length": 212_960},
        "release": {"name": "Blur", "album_artist_name": "Blur", "year": 1997, "mbid": "rel", "release_group_mbid": "rg",
                    "caa_id": 42, "caa_release_mbid": "rel-with-cover"}}})
    assert make().recording_info(["r1"])["r1"] == RecordingInfo(
        length_s=213, album="Blur", album_artist="Blur", year=1997, release_mbid="rel", release_group_mbid="rg",
        cover_url="https://coverartarchive.org/release/rel-with-cover/42-500.jpg")


@respx.mock
def test_recording_info_of_nothing_makes_no_request():
    assert make().recording_info([]) == {}
