import random

from music_recommander.models import ArtistCount
from music_recommander.normalize import norm_name
from music_recommander.seeds import pick_known_artists, pick_seeds


def _artists(prefix: str, n: int) -> list[ArtistCount]:
    return [ArtistCount(f"{prefix}{i}", None, i + 1) for i in range(n)]


def test_split_70_20_10():
    recent = _artists("recent", 50)
    alltime = _artists("alltime", 50)
    successes = [f"success{i}" for i in range(5)]
    seeds = pick_seeds(recent, alltime, successes, set(), 17, random.Random(1))
    assert len(seeds) == 17 and len(set(seeds)) == 17
    assert sum(s.startswith("recent") for s in seeds) == 12
    assert sum(s.startswith("alltime") for s in seeds) == 3
    assert sum(s.startswith("success") for s in seeds) == 2


def test_recently_used_avoided():
    recent = _artists("a", 20)
    used = {norm_name(a.name) for a in recent[:15]}
    seeds = pick_seeds(recent, [], [], used, 5, random.Random(2))
    assert len(seeds) == 5
    assert not {norm_name(s) for s in seeds} & used


def test_no_recent_falls_back_to_alltime():
    seeds = pick_seeds([], _artists("alltime", 30), [], set(), 17, random.Random(3))
    assert len(seeds) == 17
    assert all(s.startswith("alltime") for s in seeds)


def test_reuse_when_exhausted():
    recent = _artists("a", 3)
    used = {norm_name(a.name) for a in recent}
    seeds = pick_seeds(recent, [], [], used, 3, random.Random(4))
    assert sorted(seeds) == ["a0", "a1", "a2"]


def test_empty_everything():
    assert pick_seeds([], [], [], set(), 17, random.Random(5)) == []


def test_no_duplicate_norm_names_across_pools():
    recent = [ArtistCount("The Band", None, 5)]
    alltime = [ArtistCount("Band", None, 5), ArtistCount("Other", None, 1)]
    seeds = pick_seeds(recent, alltime, ["the band"], set(), 3, random.Random(6))
    assert sorted(norm_name(s) for s in seeds) == ["band", "other"]


def test_deterministic_for_seed():
    recent = _artists("r", 40)
    a = pick_seeds(recent, [], [], set(), 10, random.Random(7))
    b = pick_seeds(recent, [], [], set(), 10, random.Random(7))
    assert a == b


def test_pick_known_artists_weighted_without_replacement():
    recent = _artists("r", 30)
    picked = pick_known_artists(recent, 13, random.Random(8))
    assert len(picked) == 13
    assert len({a.name for a in picked}) == 13
    assert all(isinstance(a, ArtistCount) for a in picked)


def test_pick_known_artists_heavy_weight_favoured():
    pool = [ArtistCount("heavy", None, 10_000)] + _artists("l", 5)
    firsts = [pick_known_artists(pool, 1, random.Random(i))[0].name for i in range(20)]
    assert firsts.count("heavy") >= 18


def test_pick_known_artists_n_exceeds_pool():
    recent = _artists("r", 4)
    picked = pick_known_artists(recent, 10, random.Random(9))
    assert sorted(a.name for a in picked) == ["r0", "r1", "r2", "r3"]


def test_blank_names_never_picked_or_blocking():
    recent = [ArtistCount("", None, 50), ArtistCount("Кино", None, 1)]
    seeds = pick_seeds(recent, [], [], {""}, 2, random.Random(0))
    assert seeds == ["Кино"]
