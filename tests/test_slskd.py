import json

import httpx
import pytest
import respx

from scout.slskd import SlskdClient, SlskdError

URL = "http://slskd:5030"
API = f"{URL}/api/v0"


def make() -> SlskdClient:
    return SlskdClient(httpx.Client(), URL, "key", sleep=lambda _s: None)


RESPONSE = {
    "username": "alice",
    "hasFreeUploadSlot": True,
    "queueLength": 2,
    "uploadSpeed": 500_000,
    "files": [
        {"filename": "@@a\\Music\\Blur\\Blur\\02 - Song 2.flac", "size": 9_000_000, "extension": "flac",
         "bitRate": None, "length": 122, "isLocked": False},
        {"filename": "@@a\\Music\\Blur\\Blur\\cover.jpg", "size": 1000, "extension": "jpg"},
    ],
}


@respx.mock
def test_search_returns_files_with_their_peer_and_deletes_the_search():
    create = respx.post(f"{API}/searches").respond(200, json={"id": "s1"})
    respx.get(f"{API}/searches/s1").respond(200, json={"isComplete": True})
    respx.get(f"{API}/searches/s1/responses").respond(200, json=[RESPONSE])
    delete = respx.delete(f"{API}/searches/s1").respond(204)

    files = make().search("blur song 2")

    assert create.calls[0].request.headers["X-API-Key"] == "key"
    body = json.loads(create.calls[0].request.read())
    assert body["searchText"] == "blur song 2" and body["responseLimit"] == 100
    assert [f.filename for f in files] == [RESPONSE["files"][0]["filename"], RESPONSE["files"][1]["filename"]]
    song = files[0]
    assert (song.username, song.size, song.extension, song.length_s, song.locked) == (
        "alice", 9_000_000, "flac", 122, False)
    assert (song.free_slot, song.queue_length, song.upload_speed) == (True, 2, 500_000)
    assert delete.called


@respx.mock
def test_search_still_running_is_stopped_then_read():
    respx.post(f"{API}/searches").respond(200, json={"id": "s1"})
    states = iter([{"isComplete": False}] * 20 + [{"isComplete": True}])
    respx.get(f"{API}/searches/s1").mock(side_effect=lambda _r: httpx.Response(200, json=next(states)))
    stop = respx.put(f"{API}/searches/s1").respond(200)
    respx.get(f"{API}/searches/s1/responses").respond(200, json=[RESPONSE])
    respx.delete(f"{API}/searches/s1").respond(204)

    assert len(make().search("blur song 2")) == 2
    assert stop.called


@respx.mock
def test_search_creation_retries_while_slskd_is_busy():
    replies = iter([httpx.Response(429), httpx.Response(429), httpx.Response(200, json={"id": "s1"})])
    create = respx.post(f"{API}/searches").mock(side_effect=lambda _r: next(replies))
    respx.get(f"{API}/searches/s1").respond(200, json={"isComplete": True})
    respx.get(f"{API}/searches/s1/responses").respond(200, json=[])
    respx.delete(f"{API}/searches/s1").respond(204)

    assert make().search("x") == []
    assert create.call_count == 3


@respx.mock
def test_search_deleted_even_when_reading_fails():
    respx.post(f"{API}/searches").respond(200, json={"id": "s1"})
    respx.get(f"{API}/searches/s1").respond(500)
    delete = respx.delete(f"{API}/searches/s1").respond(204)

    with pytest.raises(SlskdError):
        make().search("x")
    assert delete.called


@respx.mock
def test_check_reports_refused_key():
    respx.get(f"{API}/searches").respond(401)
    with pytest.raises(SlskdError, match="401"):
        make().check()


@respx.mock
def test_unreachable_slskd_raises_slskd_error():
    respx.get(f"{API}/searches").mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(SlskdError):
        make().check()


@respx.mock
def test_enqueue_posts_the_file_to_its_user():
    route = respx.post(f"{API}/transfers/downloads/alice").respond(201)
    make().enqueue("alice", "@@a\\x.flac", 123)
    assert json.loads(route.calls[0].request.read()) == [{"filename": "@@a\\x.flac", "size": 123}]


@respx.mock
def test_transfer_finds_the_file_state():
    respx.get(f"{API}/transfers/downloads/alice").respond(200, json={
        "username": "alice",
        "directories": [{"directory": "@@a\\Blur", "files": [
            {"id": "t1", "filename": "@@a\\Blur\\other.flac", "state": "Queued, Remotely", "bytesTransferred": 0},
            {"id": "t2", "filename": "@@a\\Blur\\song.flac", "state": "InProgress", "bytesTransferred": 4096},
        ]}],
    })
    transfer = make().transfer("alice", "@@a\\Blur\\song.flac")
    assert (transfer.id, transfer.state, transfer.bytes_transferred) == ("t2", "InProgress", 4096)
    assert not transfer.done and not transfer.failed


@respx.mock
def test_transfer_unknown_user_or_file_is_none():
    respx.get(f"{API}/transfers/downloads/bob").respond(404)
    assert make().transfer("bob", "x") is None


@pytest.mark.parametrize(("state", "done", "failed"), [
    ("Completed, Succeeded", True, False),
    ("Completed, Errored", False, True),
    ("Completed, Rejected", False, True),
    ("Completed, Cancelled", False, True),
    ("Completed, TimedOut", False, True),
    ("Queued, Remotely", False, False),
])
@respx.mock
def test_transfer_states(state, done, failed):
    respx.get(f"{API}/transfers/downloads/alice").respond(200, json={"directories": [
        {"files": [{"id": "t", "filename": "f", "state": state, "bytesTransferred": 0}]}]})
    transfer = make().transfer("alice", "f")
    assert (transfer.done, transfer.failed) == (done, failed)


@respx.mock
def test_remove_cancels_and_forgets_the_transfer():
    route = respx.delete(f"{API}/transfers/downloads/alice/t1").respond(204)
    make().remove("alice", "t1")
    assert route.calls[0].request.url.params["remove"] == "true"
