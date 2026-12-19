import httpx
import pytest
import respx

from scout.library import (
    JellyfinLibrary,
    LibraryUnavailable,
    in_discoveries,
    track_matches,
)
from scout.models import LibTrack

URL = "http://jf:8096"


def make(url=URL):
    return JellyfinLibrary(httpx.Client(), url, "key", "Alice", "/music/explo/")


def item(i, **kw):
    base = {
        "Name": f"Song {i}",
        "Artists": ["Artist"],
        "Path": f"/music/Artist/Album/{i}.flac",
        "ProviderIds": {},
        "UserData": {"IsFavorite": False},
    }
    base.update(kw)
    return base


def lib(title="Black Hole Sun", artists=("Soundgarden",), mbid=None, path="/x"):
    return LibTrack(title, artists, path, mbid, False)


@respx.mock
def test_tracks_paginated_and_mapped():
    respx.get(f"{URL}/Users").respond(
        200, json=[{"Id": "u0", "Name": "Bob"}, {"Id": "u1", "Name": "ALICE"}]
    )
    fav = item(
        0,
        ProviderIds={"MusicBrainzRecording": "mbid-1"},
        UserData={"IsFavorite": True},
    )
    route = respx.get(f"{URL}/Users/u1/Items")
    route.side_effect = [
        httpx.Response(
            200,
            json={"Items": [fav] + [item(i) for i in range(1, 1000)], "TotalRecordCount": 1500},
        ),
        httpx.Response(
            200,
            json={"Items": [item(i) for i in range(1000, 1500)], "TotalRecordCount": 1500},
        ),
    ]
    tracks = make(URL + "/").tracks()
    assert len(tracks) == 1500
    assert tracks[0].favorite is True
    assert tracks[0].recording_mbid == "mbid-1"
    assert tracks[1].favorite is False and tracks[1].recording_mbid is None
    first, second = route.calls[0].request, route.calls[1].request
    assert first.headers["Authorization"] == 'MediaBrowser Token="key"'
    assert first.url.params["StartIndex"] == "0"
    assert second.url.params["StartIndex"] == "1000"
    assert first.url.params["Limit"] == "1000"
    assert first.url.params["IncludeItemTypes"] == "Audio"
    assert first.url.params["Fields"] == "Path,ProviderIds"


@respx.mock
def test_mapping_fallbacks():
    respx.get(f"{URL}/Users").respond(200, json=[{"Id": "u", "Name": "alice"}])
    respx.get(f"{URL}/Users/u/Items").respond(
        200,
        json={
            "Items": [
                {"Name": "A", "Path": "/p", "AlbumArtist": "AA", "ProviderIds": {"MusicBrainzRecording": ""}},
                {"Name": "B", "Path": "/q", "Artists": []},
            ],
            "TotalRecordCount": 2,
        },
    )
    a, b = make().tracks()
    assert a.artists == ("AA",) and a.recording_mbid is None and a.favorite is False
    assert b.artists == ()


@respx.mock
def test_unknown_user_raises():
    respx.get(f"{URL}/Users").respond(200, json=[{"Id": "u0", "Name": "Bob"}])
    with pytest.raises(LibraryUnavailable, match="Jellyfin user not found"):
        make().tracks()


@respx.mock
def test_http_error_raises_unavailable():
    respx.get(f"{URL}/Users").respond(500)
    with pytest.raises(LibraryUnavailable):
        make().tracks()


@respx.mock
def test_transport_error_raises_unavailable():
    respx.get(f"{URL}/Users").mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(LibraryUnavailable):
        make().tracks()


def test_track_matches_moved_file():
    t = lib(path="/music/Soundgarden/Superunknown/05.flac")
    assert track_matches(t, "Soundgarden", "Black Hole Sun - 2016 Remaster", None)


def test_track_matches_by_mbid_even_if_title_differs():
    t = lib(title="Something Else", artists=("Other",), mbid="m1")
    assert track_matches(t, "Soundgarden", "Black Hole Sun", "m1")


def test_track_matches_falls_through_when_mbids_differ():
    t = lib(mbid="m1")
    assert track_matches(t, "Soundgarden", "Black Hole Sun", "m2")


def test_track_no_match():
    assert not track_matches(lib(), "Soundgarden", "Spoonman", None)
    assert not track_matches(lib(artists=()), "Soundgarden", "Black Hole Sun", None)


def test_in_discoveries():
    assert in_discoveries(lib(path="/music/explo/a.flac"), "/music/explo/")
    assert not in_discoveries(lib(path="/music/Artist/a.flac"), "/music/explo/")


def test_in_discoveries_prefix_is_a_whole_folder():
    assert in_discoveries(lib(path="/music/explo/a.flac"), "/music/explo")
    assert not in_discoveries(lib(path="/music/explosions/a.flac"), "/music/explo")
    assert not in_discoveries(lib(path="/music/explosions/a.flac"), "/music/explo/")
    assert in_discoveries(lib(path="/music/explo/sub/a.flac"), "/music/explo//")


@respx.mock
def test_tracks_keep_the_jellyfin_id():
    respx.get(f"{URL}/Users").respond(200, json=[{"Id": "u1", "Name": "Alice"}])
    respx.get(f"{URL}/Users/u1/Items").respond(
        200, json={"Items": [item(0, Id="item-0")], "TotalRecordCount": 1}
    )
    assert make().tracks()[0].item_id == "item-0"


@respx.mock
def test_refresh_and_set_favorite_post_to_jellyfin():
    respx.get(f"{URL}/Users").respond(200, json=[{"Id": "u1", "Name": "Alice"}])
    refresh = respx.post(f"{URL}/Library/Refresh").respond(204)
    favorite = respx.post(f"{URL}/Users/u1/FavoriteItems/item-9").respond(200, json={})
    library = make()

    library.refresh()
    library.set_favorite("item-9")

    assert refresh.called and favorite.called
    assert favorite.calls[0].request.headers["Authorization"] == 'MediaBrowser Token="key"'


@respx.mock
def test_set_favorite_failure_raises_library_unavailable():
    respx.get(f"{URL}/Users").respond(200, json=[{"Id": "u1", "Name": "Alice"}])
    respx.post(f"{URL}/Users/u1/FavoriteItems/x").respond(500)
    with pytest.raises(LibraryUnavailable):
        make().set_favorite("x")


@respx.mock
def test_replace_playlist_deletes_the_old_one_and_creates_it_again():
    respx.get(f"{URL}/Users").respond(200, json=[{"Id": "u1", "Name": "Alice"}])
    listing = respx.get(f"{URL}/Users/u1/Items").respond(200, json={"Items": [
        {"Id": "old", "Name": "scout"}, {"Id": "keep", "Name": "Scouting"}]})
    deleted = respx.delete(f"{URL}/Items/old").respond(204)
    created = respx.post(f"{URL}/Playlists").respond(200, json={"Id": "new"})

    assert make().replace_playlist("Scout", ["a", "b"]) == "new"

    assert listing.calls[0].request.url.params["IncludeItemTypes"] == "Playlist"
    assert deleted.called
    import json
    assert json.loads(created.calls[0].request.content) == {
        "Name": "Scout", "Ids": ["a", "b"], "UserId": "u1", "MediaType": "Audio", "IsPublic": False}


@respx.mock
def test_replace_playlist_fails_cleanly():
    respx.get(f"{URL}/Users").respond(200, json=[{"Id": "u1", "Name": "Alice"}])
    respx.get(f"{URL}/Users/u1/Items").respond(200, json={"Items": [{"Id": "old", "Name": "Scout"}]})
    deleted = respx.delete(f"{URL}/Items/old").respond(204)
    respx.post(f"{URL}/Playlists").respond(500)
    with pytest.raises(LibraryUnavailable):
        make().replace_playlist("Scout", ["a"])
    assert not deleted.called  # last week's playlist is kept
