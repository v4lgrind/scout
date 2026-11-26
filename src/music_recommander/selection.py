"""Validate LLM proposals, ask for replacements, fall back to popular tracks and compose the playlist."""

import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .history import KnownSets
from .models import (
    Accepted,
    ArtistCount,
    Category,
    GenerationStats,
    Recommendation,
    Rejection,
    ResolvedArtist,
)
from .normalize import norm_name, norm_title
from .prompting import Profile, Prompts, render_known, render_new, render_replacement
from .resolver import popular_track, resolve_artist, resolve_title

QUOTA_NEW = 40
QUOTA_KNOWN = 10
MIN_TOTAL = 40
MAX_ROUNDS = 3
SEEDS_PER_CALL = 5
MAX_REPLACEMENTS_PER_CALL = 15

_QUOTA: dict[Category, int] = {"new": QUOTA_NEW, "known": QUOTA_KNOWN}
_CATEGORIES: tuple[Category, ...] = ("new", "known")
_CONFIDENCE = {"high": 0, "medium": 1, "low": 2}
_FALLBACK_REASONS = {"title_not_found", "already_played"}


@dataclass
class Exclusions:
    artist_mbids: set[str]
    artist_names: set[str]  # normalized
    recording_mbids: set[str]

    def has_artist(self, mbid: str | None, name: str) -> bool:
        if mbid is not None and mbid in self.artist_mbids:
            return True
        key = norm_name(name)
        return key != "" and key in self.artist_names


@dataclass
class SelectionContext:
    mb: Any
    lb: Any
    llm: Any
    prompts: Prompts
    profile: Profile
    known: KnownSets
    exclusions: Exclusions
    new_seeds: list[str]
    known_artists: list[tuple[ArtistCount, list[str]]]  # (artist, played titles)
    played: Callable[[ResolvedArtist], tuple[set[str], set[str]]]  # (recording mbids, title norms)
    library_played: set[tuple[str, str]]  # (norm artist, norm title)
    rng: random.Random


@dataclass
class SelectionResult:
    tracks: list[Accepted]
    stats: GenerationStats
    rejections: list[tuple[int, Rejection]]


class InsufficientTracks(Exception):
    def __init__(self, count: int, stats: GenerationStats, rejections: list[tuple[int, Rejection]]):
        super().__init__(f"only {count} valid tracks (minimum {MIN_TOTAL})")
        self.count = count
        self.stats = stats
        self.rejections = rejections


def _by_confidence(items: list, rec: Callable = lambda x: x) -> list:
    return sorted(items, key=lambda x: _CONFIDENCE[rec(x).confidence])


def _chunks(items: list, size: int) -> list[list]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _never_played(ctx: SelectionContext, artist: ResolvedArtist) -> tuple[set[str], set[str]]:
    """Recording MBIDs and title norms a known artist's track must avoid."""
    mbids, titles = ctx.played(artist)
    name = norm_name(artist.name)
    library = {t for a, t in ctx.library_played if name and a == name}
    return mbids | ctx.exclusions.recording_mbids, titles | library


def _is_requested(ctx: SelectionContext, artist: ResolvedArtist) -> bool:
    name = norm_name(artist.name)
    return any(
        (a.mbid is not None and a.mbid == artist.mbid) or (name != "" and norm_name(a.name) == name)
        for a, _ in ctx.known_artists
    )


def validate(
    ctx: SelectionContext, rec: Recommendation, category: Category, accepted_mbids: set[str]
) -> Accepted | Rejection:
    artist = resolve_artist(ctx.mb, rec.artist, rec.country, rec.active_decade)
    if artist is None:
        return Rejection(category, rec, "artist_not_found")
    if category == "new":
        if ctx.known.contains(artist.mbid, artist.name) or ctx.known.contains(None, rec.artist):
            return Rejection(category, rec, "known_artist")
        if ctx.exclusions.has_artist(artist.mbid, artist.name):
            return Rejection(category, rec, "recently_suggested")
    elif not _is_requested(ctx, artist):
        return Rejection(category, rec, "not_requested")
    if artist.mbid in accepted_mbids:
        return Rejection(category, rec, "duplicate")

    avoid_mbids, avoid_titles = _never_played(ctx, artist) if category == "known" else (set(), set())
    titles = [h for h in rec.titles if h.title.strip()]
    if not titles:
        track = popular_track(ctx.lb, ctx.mb, artist, avoid_mbids, avoid_titles)
        if track is None:
            return Rejection(category, rec, "title_not_found", artist=artist)
        return Accepted(category, rec, track, "fallback")
    track = resolve_title(ctx.mb, artist, titles)
    if track is None:
        return Rejection(category, rec, "title_not_found", artist=artist)
    title = norm_title(track.title)
    if track.recording_mbid in avoid_mbids or (title != "" and title in avoid_titles):
        return Rejection(category, rec, "already_played", artist=artist)
    return Accepted(category, rec, track, "llm")


class _Selection:
    def __init__(self, ctx: SelectionContext):
        self.ctx = ctx
        self.system = ctx.prompts.system.render()
        self.stats = GenerationStats()
        self.accepted: dict[Category, list[Accepted]] = {"new": [], "known": []}
        self.accepted_mbids: set[str] = set()
        self.rejections: list[tuple[int, Rejection]] = []

    def under_quota(self, category: Category) -> bool:
        return len(self.accepted[category]) < _QUOTA[category]

    def accept(self, a: Accepted) -> None:
        self.accepted[a.category].append(a)
        self.accepted_mbids.add(a.track.artist_mbid)

    def ask(self, user: str) -> list[Recommendation]:
        self.stats.llm_calls += 1
        recs = self.ctx.llm.recommend(self.system, user)
        self.stats.proposals += len(recs)
        return recs

    def check(self, rnd: int, category: Category, recs: list[Recommendation]) -> list[Rejection]:
        rejected = []
        for rec in _by_confidence(recs):
            result = validate(self.ctx, rec, category, self.accepted_mbids)
            if isinstance(result, Accepted):
                self.accept(result)
            else:
                rejected.append(result)
                self.rejections.append((rnd, result))
                self.stats.rejections[result.reason] += 1
        return rejected

    def initial(self) -> dict[Category, list[Rejection]]:
        p = self.ctx.prompts
        new: list[Recommendation] = []
        for seeds in _chunks(self.ctx.new_seeds, SEEDS_PER_CALL):
            new += self.ask(render_new(p, self.ctx.profile, seeds))
        pending = {"new": self.check(0, "new", new), "known": []}
        if self.ctx.known_artists:
            known = self.ask(render_known(p, [(a.name, titles) for a, titles in self.ctx.known_artists]))
            pending["known"] = self.check(0, "known", known)
        return pending

    def replace(self, pending: dict[Category, list[Rejection]]) -> None:
        for rnd in range(1, MAX_ROUNDS + 1):
            todo = [c for c in _CATEGORIES if self.under_quota(c) and pending[c]]
            if not todo:
                return
            self.stats.rounds = rnd
            nxt: dict[Category, list[Rejection]] = {"new": [], "known": []}
            for category in todo:
                for chunk in _chunks(pending[category], MAX_REPLACEMENTS_PER_CALL):
                    names = [a.track.artist_name for c in _CATEGORIES for a in self.accepted[c]]
                    user = render_replacement(self.ctx.prompts, chunk, names, category)
                    nxt[category] += self.check(rnd, category, self.ask(user))
            pending = nxt

    def fallback(self) -> None:
        for _, rej in self.rejections:
            c, artist = rej.category, rej.artist
            if rej.reason not in _FALLBACK_REASONS or artist is None:
                continue
            if not self.under_quota(c) or artist.mbid in self.accepted_mbids:
                continue
            avoid = _never_played(self.ctx, artist) if c == "known" else (set(), set())
            track = popular_track(self.ctx.lb, self.ctx.mb, artist, *avoid)
            if track is not None:
                self.accept(Accepted(c, rej.rec, track, "fallback"))

    def compose(self) -> list[Accepted]:
        new = _by_confidence(self.accepted["new"], lambda a: a.rec)
        known = _by_confidence(self.accepted["known"], lambda a: a.rec)
        n_new, n_known = min(len(new), QUOTA_NEW), min(len(known), QUOTA_KNOWN)
        spare = QUOTA_NEW + QUOTA_KNOWN - n_new - n_known
        extra_known = min(spare, len(known) - n_known)
        extra_new = min(spare - extra_known, len(new) - n_new)
        return new[: n_new + extra_new] + known[: n_known + extra_known]


def select(ctx: SelectionContext) -> SelectionResult:
    s = _Selection(ctx)
    s.replace(s.initial())
    s.fallback()
    tracks = s.compose()
    s.stats.accepted = len(tracks)
    s.stats.fallbacks = sum(1 for t in tracks if t.source == "fallback")
    if len(tracks) < MIN_TOTAL:
        raise InsufficientTracks(len(tracks), s.stats, s.rejections)
    ctx.rng.shuffle(tracks)
    return SelectionResult(tracks, s.stats, s.rejections)
