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
    states = iter([{"isComplete": False}] * 16 + [{"isComplete": True}])
    respx.get(f"{API}/searches/s1").mock(side_effect=lambda _r: httpx.Response(200, json=next(states)))
    stop = respx.put(f"{API}/searches/s1").respond(200)
    respx.get(f"{API}/searches/s1/responses").respond(200, json=[RESPONSE])
    respx.delete(f"{API}/searches/s1").respond(204)

    assert len(make().search("blur song 2")) == 2
    assert stop.called


@respx.mock
def test_search_that_never_stops_raises_instead_of_reporting_nothing():
    respx.post(f"{API}/searches").respond(200, json={"id": "s1"})
    respx.get(f"{API}/searches/s1").respond(200, json={"isComplete": False})
    respx.put(f"{API}/searches/s1").respond(200)
    responses = respx.get(f"{API}/searches/s1/responses").respond(200, json=[])
    delete = respx.delete(f"{API}/searches/s1").respond(204)

    with pytest.raises(SlskdError):
        make().search("x")
    assert not responses.called and delete.called


@respx.mock
def test_search_creation_gives_up_after_five_busy_answers():
    create = respx.post(f"{API}/searches").respond(429)
    with pytest.raises(SlskdError):
        make().search("x")
    assert create.call_count == 5


@respx.mock
def test_search_without_id_raises():
    respx.post(f"{API}/searches").respond(200, json={})
    with pytest.raises(SlskdError, match="search id"):
        make().search("x")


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
def test_check_accepts_a_read_write_key():
    respx.get(f"{API}/searches").respond(200, json=[])
    probe = respx.put(url__regex=rf"{API}/searches/[0-9a-f-]{{36}}").respond(404)
    make().check()
    assert probe.called


@respx.mock
def test_check_refuses_a_read_only_key():
    respx.get(f"{API}/searches").respond(200, json=[])
    respx.put(url__regex=rf"{API}/searches/.+").respond(403)
    with pytest.raises(SlskdError, match="read-only"):
        make().check()


@respx.mock
def test_unreachable_slskd_raises_slskd_error():
    respx.get(f"{API}/searches").mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(SlskdError):
        make().check()


@respx.mock
def test_enqueue_posts_the_file_to_its_user_and_returns_the_transfer_id():
    route = respx.post(f"{API}/transfers/downloads/alice").respond(
        201, json={"enqueued": [{"id": "t1"}], "failed": []})
    assert make().enqueue("alice", "@@a\\x.flac", 123) == "t1"
    assert json.loads(route.calls[0].request.read()) == [{"filename": "@@a\\x.flac", "size": 123}]


@pytest.mark.parametrize("reply", [
    {"enqueued": [], "failed": [{"filename": "x", "reason": "Skipped: Already in progress"}]},
    {"enqueued": [], "failed": []},
    None,
])
@respx.mock
def test_enqueue_not_accepted_raises(reply):
    respx.post(f"{API}/transfers/downloads/alice").respond(200, json=reply)
    with pytest.raises(SlskdError):
        make().enqueue("alice", "x", 1)


@respx.mock
def test_enqueue_retries_while_slskd_is_busy():
    replies = iter([httpx.Response(429), httpx.Response(201, json={"enqueued": [{"id": "t1"}]})])
    respx.post(f"{API}/transfers/downloads/alice").mock(side_effect=lambda _r: next(replies))
    assert make().enqueue("alice", "x", 1) == "t1"


@pytest.mark.parametrize("username", ["a#b", "a/b", "100%", "a?b", "a b"])
@respx.mock
def test_usernames_are_one_encoded_path_segment(username):
    route = respx.post(url__startswith=f"{API}/transfers/downloads/").respond(
        201, json={"enqueued": [{"id": "t1"}]})
    make().enqueue(username, "x", 1)
    raw = route.calls[0].request.url.raw_path.decode()
    assert raw.startswith("/api/v0/transfers/downloads/") and raw.count("/") == 5
    assert "#" not in raw and "?" not in raw


@respx.mock
def test_transfer_reads_the_state_by_id():
    respx.get(f"{API}/transfers/downloads/alice/t2").respond(
        200, json={"id": "t2", "state": "InProgress", "bytesTransferred": 4096})
    transfer = make().transfer("alice", "t2")
    assert (transfer.id, transfer.state, transfer.bytes_transferred) == ("t2", "InProgress", 4096)
    assert not transfer.done and not transfer.failed


@respx.mock
def test_transfer_unknown_is_none():
    respx.get(f"{API}/transfers/downloads/bob/t9").respond(404)
    assert make().transfer("bob", "t9") is None


@pytest.mark.parametrize(("state", "done", "failed"), [
    ("Completed, Succeeded", True, False),
    ("Completed, Errored", False, True),
    ("Completed, Rejected", False, True),
    ("Completed, Cancelled", False, True),
    ("Completed, TimedOut", False, True),
    ("Completed, Aborted", False, True),
    ("Queued, Remotely", False, False),
])
@respx.mock
def test_transfer_states(state, done, failed):
    respx.get(f"{API}/transfers/downloads/alice/t").respond(200, json={"state": state})
    transfer = make().transfer("alice", "t")
    assert (transfer.done, transfer.failed) == (done, failed)


@respx.mock
def test_remove_cancels_and_forgets_the_transfer():
    route = respx.delete(f"{API}/transfers/downloads/alice/t1").respond(204)
    make().remove("alice", "t1")
    assert route.calls[0].request.url.params["remove"] == "true"


@respx.mock
def test_remove_already_gone_is_fine():
    respx.delete(f"{API}/transfers/downloads/alice/t1").respond(404)
    make().remove("alice", "t1")


def test_extension_falls_back_to_the_file_name_only():
    from scout.slskd import _extension
    assert _extension({"filename": "@@a\\Blur.1994\\track"}) == ""
    assert _extension({"filename": "@@a\\Blur\\Song.FLAC"}) == "flac"
    assert _extension({"extension": ".mp3"}) == "mp3"
