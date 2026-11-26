import json

import httpx
import pytest
import respx

from music_recommander.listenbrainz import (
    ListenBrainzClient,
    ListenBrainzError,
    ListenBrainzUnavailable,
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
