from fakes import FakeLB, FakeMB
from scout.listenbrainz import ListenBrainzError, LookupMatch, PopularRecording
from scout.models import ResolvedArtist, TitleHint, Track
from scout.musicbrainz import ArtistCandidate, RecordingCandidate
from scout.resolver import lookup_tracks, popular_track, resolve_artist, resolve_title

ART = ResolvedArtist("a1", "Radiohead")


def artist(mbid, name, score=100, country=None, begin=None, end=None, aliases=()):
    return ArtistCandidate(mbid, name, score, country, begin, end, tuple(aliases))


def rec(mbid, title, score=100, artists=("a1",), releases=()):
    return RecordingCandidate(mbid, title, score, tuple(artists), tuple(releases))


def test_homonyms_disambiguated_by_country_and_decade():
    mb = FakeMB(
        artists={
            "Nirvana": [
                artist("gb", "Nirvana", 100, "GB", 1965, 1972),
                artist("us", "Nirvana", 90, "US", 1987, 1994),
            ]
        }
    )
    assert resolve_artist(mb, "Nirvana", "US", "1990s").mbid == "us"
    assert resolve_artist(mb, "Nirvana", "", "1960's").mbid == "gb"


def test_score_breaks_ties_without_hints():
    mb = FakeMB(artists={"X": [artist("lo", "X", 50), artist("hi", "X", 90)]})
    assert resolve_artist(mb, "X", "", "").mbid == "hi"


def test_no_exact_name_match_returns_none():
    mb = FakeMB(artists={"Nirvana": [artist("uk", "Nirvana UK")]})
    assert resolve_artist(mb, "Nirvana", "", "") is None


def test_alias_match():
    mb = FakeMB(
        artists={"Sigur Ros": [artist("s", "Sigur Rós", aliases=["Sigur Ros"])]}
    )
    assert resolve_artist(mb, "Sigur Ros", "", "") == ResolvedArtist("s", "Sigur Rós")


def test_title_found_prefers_album():
    mb = FakeMB(
        recordings={
            ("a1", "Creep"): [
                rec("r1", "Creep", 100, releases=["Best Of"]),
                rec("r2", "Creep", 80, releases=["Pablo Honey"]),
            ]
        }
    )
    track = resolve_title(mb, ART, [TitleHint(title="Creep", album="Pablo Honey")])
    assert track is not None and track.recording_mbid == "r2"
    assert track.artist_name == "Radiohead" and track.title == "Creep"


def test_title_without_album_match_picks_highest_score():
    mb = FakeMB(
        recordings={
            ("a1", "Creep"): [rec("r1", "Creep", 70), rec("r2", "Creep", 95)]
        }
    )
    assert resolve_title(mb, ART, [TitleHint(title="Creep")]).recording_mbid == "r2"


def test_title_requires_artist_and_title_match():
    mb = FakeMB(
        recordings={
            ("a1", "Creep"): [
                rec("r1", "Creep", artists=("other",)),
                rec("r2", "Creeps"),
            ]
        }
    )
    assert resolve_title(mb, ART, [TitleHint(title="Creep")]) is None


def test_title_first_matching_hint_wins():
    mb = FakeMB(
        recordings={
            ("a1", "Nope"): [],
            ("a1", "Creep"): [rec("r1", "Creep")],
            ("a1", "Karma Police"): [rec("r2", "Karma Police")],
        }
    )
    hints = [TitleHint(title="Nope"), TitleHint(title="Creep"), TitleHint(title="Karma Police")]
    assert resolve_title(mb, ART, hints).recording_mbid == "r1"


def test_title_not_found_returns_none():
    assert resolve_title(FakeMB(), ART, [TitleHint(title="Creep")]) is None


def test_popular_first_non_excluded():
    a = PopularRecording("ra", "A", 10)
    b = PopularRecording("rb", "B", 5)
    lb = FakeLB(popular={"a1": [a, b]})
    track = popular_track(lb, FakeMB(), ART, {"ra"}, set())
    assert track is not None and track.recording_mbid == "rb"
    assert track.artist_mbid == "a1" and track.title == "B"
    # excluded by title norm
    track = popular_track(lb, FakeMB(), ART, set(), {"a"})
    assert track.recording_mbid == "rb"


def test_browse_fallback_most_frequent():
    lb = FakeLB(raise_popular=True)
    mb = FakeMB(
        browse={"a1": [rec("1", "A"), rec("2", "C"), rec("3", "C")]}
    )
    track = popular_track(lb, mb, ART, set(), set())
    assert track.title == "C" and track.recording_mbid == "2"

    mb = FakeMB(
        browse={"a1": [rec("1", "A"), rec("2", "B"), rec("3", "B"), rec("4", "C")]}
    )
    track = popular_track(lb, mb, ART, set(), {"b"})
    assert track.title == "A"


def test_nothing_available_returns_none():
    assert popular_track(FakeLB(), FakeMB(), ART, set(), set()) is None


def test_cyrillic_name_does_not_match_longer_name():
    mb = FakeMB(artists={"Кино": [artist("kf", "Кино-Фильм")]})
    assert resolve_artist(mb, "Кино", "", "") is None


def test_cyrillic_exact_name_preferred_over_longer_name():
    mb = FakeMB(artists={"Кино": [artist("kf", "Кино-Фильм", 100), artist("k", "Кино", 90)]})
    assert resolve_artist(mb, "Кино", "", "") == ResolvedArtist("k", "Кино")


def test_cjk_name_resolves_only_exact():
    mb = FakeMB(
        artists={"宇多田ヒカル": [artist("x", "椎名林檎", 100), artist("u", "宇多田ヒカル", 80)]}
    )
    assert resolve_artist(mb, "宇多田ヒカル", "", "") == ResolvedArtist("u", "宇多田ヒカル")


def test_blank_name_never_resolves():
    mb = FakeMB(artists={" ": [artist("x", "", 100)]})
    assert resolve_artist(mb, " ", "", "") is None


def match(credit, title, mbids=("a1", "a2"), recording="r1"):
    return LookupMatch(tuple(mbids), credit, recording, title)


def test_lookup_tracks_accepts_exact_names():
    lb = FakeLB(lookup={("radiohead", "Creep"): match("Radiohead", "Creep (Remastered)")})
    assert lookup_tracks(lb, [("radiohead", "Creep")]) == [Track("a1", "Radiohead", "r1", "Creep (Remastered)")]


def test_lookup_tracks_rejects_fuzzy_title_and_other_artist():
    lb = FakeLB(
        lookup={
            ("Radiohead", "Creep"): match("Radiohead", "Creeping Death"),
            ("Radiohead", "Karma Police"): match("Radiohead Tribute Band", "Karma Police"),
        }
    )
    requests = [("Radiohead", "Creep"), ("Radiohead", "Karma Police"), ("Radiohead", "Nothing")]
    assert lookup_tracks(lb, requests) == [None, None, None]
    assert lb.calls == [("lookup_recordings", requests)]


def test_lookup_tracks_accepts_featuring_credit():
    lb = FakeLB(lookup={("Daft Punk", "Get Lucky"): match("Daft Punk feat. Pharrell Williams", "Get Lucky")})
    (track,) = lookup_tracks(lb, [("Daft Punk", "Get Lucky")])
    assert track == Track("a1", "Daft Punk feat. Pharrell Williams", "r1", "Get Lucky")


def test_lookup_tracks_error_returns_all_none():
    lb = FakeLB(lookup_error=ListenBrainzError("401"))
    assert lookup_tracks(lb, [("A", "S"), ("B", "T")]) == [None, None]


def test_lookup_tracks_empty_request_makes_no_call():
    lb = FakeLB()
    assert lookup_tracks(lb, []) == []
    assert lb.calls == []


def test_lookup_tracks_never_raises_on_malformed_response():
    class BadLB:
        def lookup_recordings(self, items):
            raise ValueError("not json")

    errors = []
    assert lookup_tracks(BadLB(), [("A", "Song")], errors.append) == [None]
    assert len(errors) == 1


def test_lookup_tracks_rejects_blank_artist():
    lb = FakeLB(lookup={("", "Song"): LookupMatch(("m",), "", "r", "Song")})
    assert lookup_tracks(lb, [("", "Song")]) == [None]


def test_parse_match_ignores_non_list_artist_mbids():
    from scout.listenbrainz import _parse_match

    assert _parse_match({"recording_mbid": "r", "artist_mbids": "abc", "recording_name": "S"}) is None


def test_lookup_confirms_a_title_whose_brackets_were_dropped():
    from scout.listenbrainz import LookupMatch
    from scout.resolver import _confirms

    match = LookupMatch(("br",), "Bad Religion", "r1", "21st Century (Digital Boy)")
    assert _confirms(match, "Bad Religion", "21st Century Digital Boy")


def test_popular_track_skips_remixes_and_live_versions():
    remix = PopularRecording("rr", "Fair Chance (Floating Points remix)", 50)
    live = PopularRecording("rl", "Fair Chance - Live", 40)
    original = PopularRecording("ro", "Them Changes", 10)
    lb = FakeLB(popular={"a1": [remix, live, original]})
    track = popular_track(lb, FakeMB(), ART, set(), set())
    assert track is not None and track.recording_mbid == "ro"


def test_browse_fallback_skips_variants_too():
    from scout.musicbrainz import RecordingCandidate

    mb = FakeMB(browse={"a1": [
        RecordingCandidate("m1", "Hit (Club Remix)", 100, ("a1",), ()),
        RecordingCandidate("m2", "Hit (Club Remix)", 100, ("a1",), ()),
        RecordingCandidate("m3", "Hit", 100, ("a1",), ()),
    ]})
    track = popular_track(FakeLB(), mb, ART, set(), set())
    assert track is not None and track.recording_mbid == "m3"
