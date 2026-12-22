import itertools
import random
from collections import Counter

import pytest

from fakes import FakeLB, FakeLLM, FakeMB
from scout.history import KnownSets
from scout.listenbrainz import ListenBrainzError, LookupMatch, PopularRecording
from scout.models import (
    Accepted,
    ArtistCount,
    Recommendation,
    Rejection,
    ResolvedArtist,
    TitleHint,
    Track,
)
from scout.musicbrainz import ArtistCandidate, MusicBrainzUnavailable, RecordingCandidate
from scout.prompting import Profile, load_prompts
from scout.selection import (
    Exclusions,
    InsufficientTracks,
    SelectionContext,
    select,
    validate,
)

SEEDS = [f"Seed {i}" for i in range(17)]
KNOWN = [ArtistCount(f"Known {i}", f"k{i}", 50 - i) for i in range(13)]
TITLES = ("Song", "Old Song", "Lib Song")


def build_mb() -> FakeMB:
    people = [(f"n{i}", f"New {i}") for i in range(300)] + [(a.mbid, a.name) for a in KNOWN]
    artists = {name: [ArtistCandidate(mbid, name, 100, None, None, None, ())] for mbid, name in people}
    artists["the beatles"] = [ArtistCandidate("beatles", "The Beatles", 100, "GB", 1960, 1970, ())]
    recordings = {
        (mbid, t): [RecordingCandidate(f"{mbid}:{t}", t, 100, (mbid,), ())]
        for mbid, _ in people
        for t in TITLES
    }
    return FakeMB(artists=artists, recordings=recordings)


def build_lb(**kwargs) -> FakeLB:
    mbids = [f"n{i}" for i in range(300)] + [a.mbid for a in KNOWN]
    return FakeLB(popular={m: [PopularRecording(f"{m}:Hit", "Hit", 10)] for m in mbids}, **kwargs)


def rec(artist, seed="Seed 0", titles=("Song",), confidence="medium"):
    return Recommendation(
        seed=seed, artist=artist, titles=[TitleHint(title=t) for t in titles], confidence=confidence
    )


def valid_new(seed, n):
    return rec(f"New {n}", seed)


def valid_known(i):
    return rec(f"Known {i}", f"Known {i}")


def seeds_of(user):
    line = next(x for x in user.splitlines() if x.startswith("SEEDS: "))
    return line.removeprefix("SEEDS: ").split(", ")


def rejected_seeds(user):
    return [x.removeprefix("- seed: ").split(" | ")[0] for x in user.splitlines() if x.startswith("- seed: ")]


def is_replacement(user):
    return "could not be used" in user


def script(new=valid_new, known=valid_known, known_count=13, replace=None):
    """LLM responder: 3 proposals per seed, `known_count` known proposals, one replacement per rejection.

    Callbacks may return None to drop a proposal; `n` is a global proposal counter.
    """
    counter = itertools.count()

    def respond(system, user):
        if is_replacement(user):
            out = [replace(seed, next(counter)) for seed in rejected_seeds(user)] if replace else []
        elif "SEEDS: " in user:
            out = [new(seed, next(counter)) for seed in seeds_of(user) for _ in range(3)]
        else:
            out = [known(i) for i in range(known_count)]
        return [r for r in out if r is not None]

    return respond


def make_ctx(**overrides) -> SelectionContext:
    values = {
        "mb": build_mb(),
        "lb": build_lb(),
        "llm": FakeLLM(script()),
        "prompts": load_prompts(),
        "profile": Profile(recent_top=[], alltime_top=[], successes=[], excluded=[]),
        "known": KnownSets({a.mbid for a in KNOWN}, {f"known {i}" for i in range(13)} | {"beatles"}),
        "exclusions": Exclusions(set(), set(), set()),
        "new_seeds": list(SEEDS),
        "known_artists": [(a, ["Old Song"]) for a in KNOWN],
        "played": lambda artist: (set(), {"old song"}),
        "library_played": set(),
        "rng": random.Random(0),
    }
    values.update(overrides)
    return SelectionContext(**values)


def by_category(result):
    return Counter(t.category for t in result.tracks)


def replacement_calls(llm):
    return [u for _, u in llm.calls if is_replacement(u)]


def test_happy_path_40_new_10_known():
    ctx = make_ctx()
    result = select(ctx)
    assert len(result.tracks) == 50
    assert by_category(result) == {"new": 40, "known": 10}
    assert result.stats.rounds == 0
    assert len(ctx.llm.calls) == 5
    assert result.stats.llm_calls == 5
    assert result.stats.proposals == 51 + 13
    assert result.stats.accepted == 50
    assert result.rejections == []
    assert len({t.track.artist_mbid for t in result.tracks}) == 50
    system = ctx.prompts.system.render()
    assert all(s == system for s, _ in ctx.llm.calls)


def test_known_artist_rejected_as_new():
    ctx = make_ctx()
    result = validate(ctx, rec("the beatles"), "new", set())
    assert isinstance(result, Rejection) and result.reason == "known_artist"


def test_recently_suggested_and_not_requested():
    ctx = make_ctx(exclusions=Exclusions({"n7"}, set(), set()))
    r = validate(ctx, rec("New 7"), "new", set())
    assert isinstance(r, Rejection) and r.reason == "recently_suggested"
    r = validate(ctx, rec("New 8"), "known", set())
    assert isinstance(r, Rejection) and r.reason == "not_requested"


def test_empty_titles_uses_popular_without_rejection():
    ctx = make_ctx()
    single = validate(ctx, rec("New 1", titles=()), "new", set())
    assert isinstance(single, Accepted) and single.source == "fallback"
    assert single.track.recording_mbid == "n1:Hit"

    ctx = make_ctx(llm=FakeLLM(script(new=lambda seed, n: rec(f"New {n}", seed, titles=()))))
    result = select(ctx)
    assert result.rejections == []
    assert result.stats.rejections == Counter()
    assert all(t.source == "fallback" for t in result.tracks if t.category == "new")
    assert result.stats.fallbacks == 40


def test_replacement_round_uses_same_seed():
    def new(seed, n):
        if n >= 40:
            return None
        return rec(f"Ghost {n}", seed) if n < 5 else valid_new(seed, n)

    ctx = make_ctx(llm=FakeLLM(script(new=new, replace=valid_new)))
    result = select(ctx)
    assert by_category(result) == {"new": 40, "known": 10}
    assert result.stats.rounds == 1
    [prompt] = replacement_calls(ctx.llm)
    assert rejected_seeds(prompt) == ["Seed 0", "Seed 0", "Seed 0", "Seed 1", "Seed 1"]
    assert prompt.count("artist not found in MusicBrainz") >= 5
    assert "New 5" in prompt  # accepted artists are listed
    assert [(rnd, r.reason) for rnd, r in result.rejections] == [(0, "artist_not_found")] * 5
    assert result.stats.rejections == Counter({"artist_not_found": 5})
    replaced = [t for t in result.tracks if t.rec.artist.startswith("New ") and int(t.rec.artist[4:]) >= 51]
    assert sorted(t.rec.seed for t in replaced) == ["Seed 0", "Seed 0", "Seed 0", "Seed 1", "Seed 1"]


def test_stops_after_three_rounds():
    def new(seed, n):
        if n >= 40:
            return None
        return rec(f"Ghost {n}", seed) if n < 5 else valid_new(seed, n)

    # replacements resolve to real artists but always with invented titles
    ctx = make_ctx(llm=FakeLLM(script(new=new, replace=lambda seed, n: rec(f"New {n}", seed, ("Fake",)))))
    result = select(ctx)
    assert result.stats.rounds == 3
    assert len(replacement_calls(ctx.llm)) == 3
    assert sorted({rnd for rnd, _ in result.rejections}) == [0, 1, 2, 3]
    # after the rounds, the first title_not_found artists get a popular track
    round1 = [r.artist.mbid for rnd, r in result.rejections if rnd == 1]
    fallbacks = [t for t in result.tracks if t.source == "fallback"]
    assert sorted(t.track.artist_mbid for t in fallbacks) == sorted(round1)
    assert all(t.track.title == "Hit" for t in fallbacks)
    assert by_category(result) == {"new": 40, "known": 10}


def test_later_rounds_still_forbid_artists_rejected_in_earlier_rounds():
    def new(seed, n):
        if n >= 40:
            return None
        return rec(f"Ghost {n}", seed) if n < 5 else valid_new(seed, n)

    ctx = make_ctx(llm=FakeLLM(script(new=new, replace=lambda seed, n: rec(f"New {n}", seed, ("Fake",)))))
    select(ctx)
    rounds = replacement_calls(ctx.llm)
    assert len(rounds) == 3
    for later in rounds[1:]:
        avoid = later.split("Do not reuse", 1)[1]
        assert all(f"Ghost {i}" in avoid for i in range(5))


def test_known_mode_does_not_forbid_its_own_rejected_artists():
    played = lambda artist: (set(), {"song", "old song"})  # every known proposal is already played
    ctx = make_ctx(played=played, llm=FakeLLM(script(replace=lambda seed, n: rec(seed, seed))))
    select(ctx)
    known_prompts = [p for p in replacement_calls(ctx.llm) if "keep the same artist" in p]
    assert known_prompts
    avoid = known_prompts[-1].split("Do not use", 1)[1]
    assert "Known 0" not in avoid


def test_fallback_after_rounds_for_invented_titles():
    invented = lambda seed, n: rec(f"New {n}", seed, ("Fake",))
    ctx = make_ctx(llm=FakeLLM(script(new=invented, replace=invented)))
    result = select(ctx)
    assert result.stats.rounds == 3
    assert result.stats.fallbacks == 40
    assert by_category(result) == {"new": 40, "known": 10}
    assert all(t.source == "fallback" for t in result.tracks if t.category == "new")
    # 4 new + 1 known + 3 rounds of 51 rejections in chunks of 15 (4 calls each)
    assert result.stats.llm_calls == 17 == len(ctx.llm.calls)
    assert all(len(rejected_seeds(p)) <= 15 for p in replacement_calls(ctx.llm))
    assert result.stats.proposals == 51 * 4 + 13
    assert result.stats.rejections == Counter({"title_not_found": 51 * 4})


def test_known_already_played_rejected():
    ctx = make_ctx(
        library_played={("known 1", "lib song")},
        exclusions=Exclusions(set(), set(), {"k2:Song"}),
    )
    played = validate(ctx, rec("Known 0", "Known 0", ("Old Song",)), "known", set())
    assert isinstance(played, Rejection) and played.reason == "already_played"
    assert played.artist == ResolvedArtist("k0", "Known 0")
    library = validate(ctx, rec("Known 1", "Known 1", ("Lib Song",)), "known", set())
    assert isinstance(library, Rejection) and library.reason == "already_played"
    recent = validate(ctx, rec("Known 2", "Known 2"), "known", set())
    assert isinstance(recent, Rejection) and recent.reason == "already_played"
    fine = validate(ctx, rec("Known 3", "Known 3"), "known", set())
    assert isinstance(fine, Accepted) and fine.source == "llm"


def test_known_fallback_never_played():
    ctx = make_ctx(played=lambda artist: ({f"{artist.mbid}:Hit"}, {"old song"}))
    r = validate(ctx, rec("Known 0", "Known 0", ()), "known", set())
    assert isinstance(r, Rejection) and r.reason == "title_not_found"
    ctx.lb.popular["k0"].append(PopularRecording("k0:Other", "Other", 5))
    ok = validate(ctx, rec("Known 0", "Known 0", ()), "known", set())
    assert isinstance(ok, Accepted) and ok.track.recording_mbid == "k0:Other"


def test_shortfall_filled_from_other_category():
    new = lambda seed, n: valid_new(seed, n) if n < 43 else None
    ctx = make_ctx(llm=FakeLLM(script(new=new, known_count=7)))
    result = select(ctx)
    assert by_category(result) == {"new": 43, "known": 7}
    assert result.stats.accepted == 50


def test_insufficient_raises():
    new = lambda seed, n: valid_new(seed, n) if n < 22 else None
    ctx = make_ctx(llm=FakeLLM(script(new=new, known_count=7)))
    with pytest.raises(InsufficientTracks) as exc:
        select(ctx)
    assert exc.value.count == 29
    assert exc.value.stats.accepted == 29
    assert str(exc.value) == "only 29 valid tracks (minimum 30)"


def test_thirty_tracks_are_enough_to_publish():
    new = lambda seed, n: valid_new(seed, n) if n < 23 else None
    result = select(make_ctx(llm=FakeLLM(script(new=new, known_count=7))))
    assert len(result.tracks) == 30


def test_no_duplicate_artists():
    new = lambda seed, n: rec("New 0", seed) if n == 3 else valid_new(seed, n)
    ctx = make_ctx(llm=FakeLLM(script(new=new)))
    result = select(ctx)
    dups = [r for _, r in result.rejections if r.reason == "duplicate"]
    assert [(r.rec.seed, r.rec.artist) for r in dups] == [("Seed 1", "New 0")]
    mbids = [t.track.artist_mbid for t in result.tracks]
    assert len(mbids) == len(set(mbids))


def test_surplus_trims_low_confidence_first():
    def new(seed, n):
        return rec(f"New {n}", seed, confidence="low" if n < 11 else "high")

    result = select(make_ctx(llm=FakeLLM(script(new=new))))
    assert by_category(result) == {"new": 40, "known": 10}
    assert all(t.rec.confidence == "high" for t in result.tracks if t.category == "new")


def test_short_new_filled_with_extra_known():
    new = lambda seed, n: valid_new(seed, n) if n < 37 else None
    ctx = make_ctx(llm=FakeLLM(script(new=new)))
    result = select(ctx)
    assert by_category(result) == {"new": 37, "known": 13}


def test_already_played_known_falls_back_to_popular():
    played_titles = lambda i: rec(f"Known {i}", f"Known {i}", ("Old Song",))
    ctx = make_ctx(llm=FakeLLM(script(known=played_titles, replace=lambda seed, n: None)))
    result = select(ctx)
    known = [t for t in result.tracks if t.category == "known"]
    assert len(known) == 10
    assert all(t.source == "fallback" and t.track.title == "Hit" for t in known)
    assert result.stats.rejections == Counter({"already_played": 13})


def test_exclusions_never_match_blank_names():
    ex = Exclusions(set(), {""}, set())
    assert not ex.has_artist(None, "")
    assert not ex.has_artist(None, " ")


def test_blank_title_hints_take_popular_track_path():
    ctx = make_ctx()
    blank = validate(ctx, rec("New 1", titles=("", "   ")), "new", set())
    assert isinstance(blank, Accepted) and blank.source == "fallback"
    assert blank.track.recording_mbid == "n1:Hit"
    assert not [c for c in ctx.mb.calls if c[0] == "search_recordings"]


def test_blank_title_hints_skipped_before_real_ones():
    ctx = make_ctx()
    mixed = validate(ctx, rec("New 1", titles=(" ", "Song")), "new", set())
    assert isinstance(mixed, Accepted) and mixed.source == "llm"
    assert [c for c in ctx.mb.calls if c[0] == "search_recordings"] == [("search_recordings", "n1", "Song")]


class FlakyMB(FakeMB):
    """FakeMB whose artist search raises MusicBrainzUnavailable for chosen names (or always)."""

    def __init__(self, base: FakeMB, down: set[str] | None = None, always: bool = False):
        super().__init__(base.artists, base.recordings, base.browse)
        self.down, self.always = down or set(), always

    def search_artists(self, name, limit=10):
        if self.always or name in self.down:
            self.calls.append(("search_artists", name))
            raise MusicBrainzUnavailable("busy")
        return super().search_artists(name, limit)


def test_musicbrainz_outage_on_one_proposal_skips_it():
    ctx = make_ctx(mb=FlakyMB(build_mb(), down={"New 0", "New 5"}))
    result = select(ctx)
    assert len(result.tracks) == 50
    assert "New 0" not in {t.track.artist_name for t in result.tracks}
    assert result.stats.mb_unavailable == 2
    assert all(r.rec.artist not in {"New 0", "New 5"} for _, r in result.rejections)


def test_persistent_musicbrainz_outage_aborts_with_partial_stats():
    ctx = make_ctx(mb=FlakyMB(build_mb(), always=True))
    with pytest.raises(MusicBrainzUnavailable) as info:
        select(ctx)
    stats = info.value.selection_stats
    assert stats.mb_unavailable == 3
    assert stats.proposals > 0 and stats.llm_calls > 0


def lb_match(mbid, credit, title):
    return LookupMatch((mbid,), credit, f"lb:{mbid}:{title}", title)


def lookup_calls(lb):
    return [c for c in lb.calls if c[0] == "lookup_recordings"]


def mb_calls_for(mb, *keys):
    return [c for c in mb.calls if set(c[1:]) & set(keys)]


def test_lookup_match_skips_musicbrainz():
    lb = build_lb(lookup={("New 0", "Song"): lb_match("n0", "New 0", "Song")})
    ctx = make_ctx(lb=lb)
    result = select(ctx)
    assert len(result.tracks) == 50
    [track] = [t for t in result.tracks if t.track.artist_mbid == "n0"]
    assert track.source == "llm" and track.track.recording_mbid == "lb:n0:Song"
    assert mb_calls_for(ctx.mb, "New 0", "n0") == []
    assert ("search_artists", "New 1") in ctx.mb.calls  # a miss goes through MusicBrainz
    assert result.stats.lb_matched == 1
    # one lookup per validated batch: the initial new and known proposals
    first = lookup_calls(lb)[0][1]
    assert len(lookup_calls(lb)) == 2 and ("New 0", "Song") in first


def test_lookup_requests_every_non_blank_hint():
    lb = build_lb()
    llm = FakeLLM(script(new=lambda seed, n: rec(f"New {n}", seed, ("A", " ") if n == 0 else ("B", "C"))))
    select(make_ctx(lb=lb, llm=llm))
    first = lookup_calls(lb)[0][1]
    assert first[0] == ("New 0", "A")
    assert first[1:3] == [("New 1", "B"), ("New 1", "C")]
    assert len(first) == 1 + 2 * 50


def test_lookup_second_hint_used_when_first_misses():
    lb = build_lb(lookup={("New 3", "Second"): lb_match("n3", "New 3", "Second")})
    ctx = make_ctx(lb=lb, llm=FakeLLM(script(new=lambda seed, n: rec(f"New {n}", seed, ("First", "Second")))))
    result = select(ctx)
    [track] = [t for t in result.tracks if t.track.artist_mbid == "n3"]
    assert track.track.title == "Second" and mb_calls_for(ctx.mb, "New 3", "n3") == []


def test_lookup_matched_known_artist_still_rejected():
    ctx = make_ctx()
    r = validate(ctx, rec("Fab Four"), "new", set(), prematched=Track("k0", "Known 0", "x", "Song"))
    assert isinstance(r, Rejection) and r.reason == "known_artist"
    assert ctx.mb.calls == []

    lb = build_lb(lookup={("Fab Four", "Song"): lb_match("k1", "Fab Four", "Song")})
    new = lambda seed, n: rec("Fab Four", seed) if n == 0 else valid_new(seed, n)
    ctx = make_ctx(lb=lb, llm=FakeLLM(script(new=new)))
    result = select(ctx)
    assert [r.rec.artist for _, r in result.rejections if r.reason == "known_artist"] == ["Fab Four"]
    assert mb_calls_for(ctx.mb, "Fab Four") == []


def test_lookup_matched_track_checks_artist_rules_and_history():
    ctx = make_ctx(exclusions=Exclusions({"n7"}, set(), set()))
    pre = Track("n7", "New 7", "n7:x", "Song")
    r = validate(ctx, rec("New 7"), "new", set(), prematched=pre)
    assert isinstance(r, Rejection) and r.reason == "recently_suggested"
    r = validate(ctx, rec("New 8"), "new", {"n8"}, prematched=Track("n8", "New 8", "n8:x", "Song"))
    assert isinstance(r, Rejection) and r.reason == "duplicate"
    r = validate(ctx, rec("New 9"), "known", set(), prematched=Track("n9", "New 9", "n9:x", "Song"))
    assert isinstance(r, Rejection) and r.reason == "not_requested"
    old = Track("k0", "Known 0", "k0:x", "Old Song")
    r = validate(ctx, rec("Known 0", "Known 0", ("Old Song",)), "known", set(), prematched=old)
    assert isinstance(r, Rejection) and r.reason == "already_played"
    assert r.artist == ResolvedArtist("k0", "Known 0")
    assert ctx.mb.calls == []


def test_lookup_error_disables_lookup_for_the_run():
    lb = build_lb(lookup_error=ListenBrainzError("401 unauthorized"))
    invented = lambda seed, n: rec(f"New {n}", seed, ("Fake",)) if n < 15 else valid_new(seed, n)
    ctx = make_ctx(lb=lb, llm=FakeLLM(script(new=invented, replace=valid_new)))
    result = select(ctx)
    assert len(result.tracks) == 50
    assert result.stats.rounds == 1
    assert len(lookup_calls(lb)) == 1
    assert result.stats.lb_matched == 0


def test_lb_matched_counts_every_lookup_resolved_proposal():
    lookup = {(f"New {i}", "Song"): lb_match(f"n{i}", f"New {i}", "Song") for i in range(51)}
    lookup |= {(f"Known {i}", "Song"): lb_match(f"k{i}", f"Known {i}", "Song") for i in range(13)}
    ctx = make_ctx(lb=build_lb(lookup=lookup))
    result = select(ctx)
    assert result.stats.lb_matched == 64
    assert ctx.mb.calls == []
    assert len(result.tracks) == 50


def test_lookup_matches_do_not_reset_musicbrainz_outage_counter():
    # Every other proposal is confirmed by ListenBrainz (no MusicBrainz call); the others hit a
    # MusicBrainz outage. Three MusicBrainz failures in a row must still abort the run.
    lookup = {(f"New {i}", "Song"): lb_match(f"n{i}", f"New {i}", "Song") for i in range(1, 300, 2)}
    ctx = make_ctx(mb=FlakyMB(build_mb(), always=True), lb=build_lb(lookup=lookup))
    with pytest.raises(MusicBrainzUnavailable) as info:
        select(ctx)
    assert info.value.selection_stats.mb_unavailable == 3


def test_blank_artist_is_not_sent_to_lookup():
    ctx = make_ctx(lb=build_lb(), llm=FakeLLM(script(new=lambda seed, n: rec("  ", seed) if n == 0 else valid_new(seed, n))))
    select(ctx)
    for call in ctx.lb.calls:
        if call[0] == "lookup_recordings":
            assert all(artist.strip() for artist, _ in call[1])


def test_a_batch_the_model_fails_twice_is_skipped_and_the_run_goes_on():
    from scout.llm import LLMBatchFailed

    base = script()
    calls = itertools.count()

    def respond(system, user):
        if next(calls) == 1:  # the second "new artists" batch loops twice
            raise LLMBatchFailed("LLM call exceeded 900 s twice")
        return base(system, user)

    ctx = make_ctx(llm=FakeLLM(respond))
    result = select(ctx)

    assert result.stats.llm_failed == 1
    # The lost batch leaves nothing to replace: a "more artists" request fills the gap.
    assert len(result.tracks) == 50
    assert by_category(result)["new"] == 40


def test_a_server_error_still_aborts_the_run():
    from scout.llm import LLMError

    def respond(system, user):
        raise LLMError("LLM request failed: 502")

    with pytest.raises(LLMError):
        select(make_ctx(llm=FakeLLM(respond)))


def test_tools_are_offered_and_announced_only_when_enabled():
    from scout.tools import ScoutTools

    off = make_ctx()
    select(off)
    assert off.llm.tools is None
    assert "check_artists" not in off.llm.calls[0][0]

    def respond(system, user):
        ctx.llm.tools.run("check_artists", '{"names": ["New 1"]}')
        return base(system, user)

    base = script()
    ctx = make_ctx(llm=FakeLLM(respond), tools_enabled=True)
    result = select(ctx)

    assert isinstance(ctx.llm.tools, ScoutTools)
    assert "ONE check_artists call" in ctx.llm.calls[0][0]
    assert result.stats.tool_calls == len(ctx.llm.calls)


def is_more(user):
    return "still needs" in user


def test_a_precise_model_proposing_few_artists_is_asked_for_more():
    """Eval B: one valid artist per seed, nothing rejected, so nothing to replace."""
    base = script()
    first = itertools.count(200)

    def respond(system, user):
        if is_more(user) or "SEEDS: " not in user:
            return base(system, user)
        return [valid_new(seed, next(first)) for seed in seeds_of(user)]

    ctx = make_ctx(llm=FakeLLM(respond))
    result = select(ctx)

    more = [u for _, u in ctx.llm.calls if is_more(u)]
    assert more, "no 'more artists' request"
    assert by_category(result)["new"] == 40
    import re

    assert re.search(r"still needs (\d+) more artists", more[0]).group(1) == "23"
    assert "Do not repeat any of these artists (already proposed): New 200" in more[0]


def test_more_artists_requests_rotate_through_the_seeds():
    base = script(new=lambda seed, n: valid_new(seed, n) if n < 17 else None)
    ctx = make_ctx(llm=FakeLLM(base))
    select(ctx)
    asked = [seeds_of(u) for _, u in ctx.llm.calls if is_more(u)]
    assert len(asked) == 3  # one per round, then the rounds run out
    assert all(len(s) == 6 for s in asked)
    assert asked[0] != asked[1]  # seeds already asked go to the back of the queue


def test_quotas_and_minimum_follow_the_settings():
    ctx = make_ctx(quota_new=20, quota_known=5)
    result = select(ctx)
    assert by_category(result) == {"new": 20, "known": 5}
    assert ctx.min_total() == 15  # 60 % of 25


def test_default_quotas_keep_the_30_track_minimum():
    from scout.selection import MIN_TOTAL

    assert make_ctx().min_total() == MIN_TOTAL == 30


def test_progress_is_reported_at_each_step():
    seen = []
    # New artists come with unknown titles: replacements, then popular titles, fill the gap.
    llm = FakeLLM(script(new=lambda seed, n: rec(f"New {n}", seed, titles=("Nope",))))
    select(make_ctx(llm=llm, on_progress=lambda **p: seen.append(p)))
    steps = [p["step"] for p in seen]
    assert list(dict.fromkeys(steps)) == ["ask", "check", "replace", "fallback"]
    asks = [p for p in seen if p["step"] == "ask"]
    assert (asks[0]["done"], asks[0]["total"]) == (1, 5) and asks[-1]["done"] == 5
    assert max(p["done"] for p in seen if p["step"] == "check") >= 20
    assert seen[0]["accepted"] == 0 and seen[-1]["accepted"] > 0 and all(p["target"] == 50 for p in seen)


def test_progress_never_goes_over_the_target():
    seen = []
    select(make_ctx(on_progress=lambda **p: seen.append(p)))  # 64 valid proposals for 50 places
    assert max(p["accepted"] for p in seen) == 50
