import json

from fakes import FakeLB, FakeMB
from scout.history import KnownSets
from scout.listenbrainz import ListenBrainzError, LookupMatch
from scout.musicbrainz import ArtistCandidate, MusicBrainzUnavailable
from scout.selection import Exclusions
from scout.tools import MAX_ITEMS, SCHEMAS, ScoutTools


def cand(mbid, name):
    return ArtistCandidate(mbid, name, 100, None, None, None, ())


def tools(mb=None, lb=None, known=None, excluded=None):
    return ScoutTools(
        mb or FakeMB(artists={"Grandaddy": [cand("g", "Grandaddy")], "Blur": [cand("b", "Blur")],
                              "Mew": [cand("m", "Mew")]}),
        lb or FakeLB(),
        known or KnownSets({"b"}, set()),
        excluded or Exclusions({"m"}, set(), set()),
    )


def test_check_artists_reports_existence_and_whether_the_listener_knows_them():
    out = json.loads(tools().run("check_artists", json.dumps({"names": ["Grandaddy", "Blur", "Mew", "Nobody"]})))
    assert out == [
        {"name": "Grandaddy", "exists": True, "known_to_listener": False},
        {"name": "Blur", "exists": True, "known_to_listener": True},
        {"name": "Mew", "exists": True, "known_to_listener": True},
        {"name": "Nobody", "exists": False, "known_to_listener": False},
    ]


def test_check_artists_caps_the_batch():
    mb = FakeMB()
    tools(mb=mb).check_artists([f"A{i}" for i in range(MAX_ITEMS + 5)])
    assert len(mb.calls) == MAX_ITEMS


def test_check_artists_survives_a_musicbrainz_outage():
    class DownMB(FakeMB):
        def search_artists(self, name, limit=10):
            raise MusicBrainzUnavailable("503")

    out = tools(mb=DownMB()).check_artists(["Grandaddy"])
    assert out == [{"name": "Grandaddy", "error": "lookup unavailable, decide without it"}]


def test_check_recordings_uses_one_listenbrainz_batch():
    match = LookupMatch(("g",), "Grandaddy", "r1", "The Crystal Lake")
    lb = FakeLB(lookup={("Grandaddy", "The Crystal Lake"): match})
    out = json.loads(tools(lb=lb).run("check_recordings", json.dumps(
        {"items": [{"artist": "Grandaddy", "title": "The Crystal Lake"}, {"artist": "Grandaddy", "title": "Nope"}]}
    )))
    assert out == [
        {"artist": "Grandaddy", "title": "The Crystal Lake", "exists": True},
        {"artist": "Grandaddy", "title": "Nope", "exists": False},
    ]
    assert [c[0] for c in lb.calls] == ["lookup_recordings"]


def test_check_recordings_reports_a_lookup_failure_instead_of_not_found():
    out = tools(lb=FakeLB(lookup_error=ListenBrainzError("down"))).check_recordings([("A", "T")])
    assert out == {"error": "lookup unavailable, decide without it"}


def test_bad_arguments_and_unknown_tools_return_an_error_to_the_model():
    t = tools()
    assert "error" in json.loads(t.run("check_artists", "{not json"))
    assert "error" in json.loads(t.run("delete_everything", "{}"))
    assert t.calls == 2


def test_schemas_declare_both_batch_tools():
    assert [s["function"]["name"] for s in SCHEMAS] == ["check_artists", "check_recordings"]
