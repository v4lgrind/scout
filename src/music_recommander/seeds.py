"""Seed artist picking: weighted rotation over recent, all-time and successful artists."""

import random

from music_recommander.models import ArtistCount
from music_recommander.normalize import norm_name

_Candidate = tuple[str, int]


def _weighted_order(
    pool: list[_Candidate], rng: random.Random, blocked: set[str]
) -> list[str]:
    """Names of ``pool`` in weighted-random order (without replacement), skipping ``blocked``."""
    remaining = [c for c in pool if norm_name(c[0]) and norm_name(c[0]) not in blocked]
    order: list[str] = []
    seen: set[str] = set()
    while remaining:
        name, _ = rng.choices(remaining, weights=[max(1, c[1]) for c in remaining])[0]
        order.append(name)
        seen.add(norm_name(name))
        remaining = [c for c in remaining if norm_name(c[0]) not in seen]
    return order


def pick_seeds(
    recent: list[ArtistCount],
    alltime: list[ArtistCount],
    successes: list[str],
    recently_used: set[str],
    n: int,
    rng: random.Random,
) -> list[str]:
    pools: list[list[_Candidate]] = [
        [(a.name, a.count) for a in recent],
        [(a.name, a.count) for a in alltime],
        [(s, 1) for s in successes],
    ]
    q_recent = round(0.7 * n)
    q_all = round(0.2 * n)
    quotas = [q_recent, q_all, n - q_recent - q_all]

    picked: list[str] = []
    taken: set[str] = set()

    def draw(pool: list[_Candidate], k: int, blocked: set[str]) -> None:
        for name in _weighted_order(pool, rng, blocked | taken)[: max(k, 0)]:
            picked.append(name)
            taken.add(norm_name(name))

    for pool, quota in zip(pools, quotas, strict=True):
        draw(pool, quota, recently_used)
    for blocked in (recently_used, set()):
        for pool in pools:
            draw(pool, n - len(picked), blocked)
    return picked


def pick_known_artists(
    recent: list[ArtistCount], n: int, rng: random.Random
) -> list[ArtistCount]:
    by_name = {a.name: a for a in recent}
    pool = [(a.name, a.count) for a in by_name.values()]
    return [by_name[name] for name in _weighted_order(pool, rng, set())[: max(n, 0)]]
