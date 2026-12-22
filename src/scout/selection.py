"""Validate LLM proposals, ask for replacements, fall back to popular tracks and compose the playlist."""

import logging
import random
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from .history import KnownSets
from .llm import LLMBatchFailed
from .models import (
    Accepted,
    ArtistCount,
    Category,
    GenerationStats,
    Recommendation,
    Rejection,
    ResolvedArtist,
    Track,
)
from .musicbrainz import MusicBrainzUnavailable
from .normalize import norm_name, norm_title
from .prompting import Profile, Prompts, render_known, render_more, render_new, render_replacement
from .resolver import lookup_tracks, popular_track, resolve_artist, resolve_title
from .tools import ScoutTools

QUOTA_NEW = 40
QUOTA_KNOWN = 10
MIN_TOTAL = 30  # with the default quotas; below this, last week's playlist is kept
MIN_SHARE = 0.6  # minimum share of the requested tracks needed to publish
MAX_ROUNDS = 3
SEEDS_PER_CALL = 5
MAX_REPLACEMENTS_PER_CALL = 15
# Seeds per "more artists" request, taken from those that gave the fewest accepted artists.
TOPUP_SEEDS = 6
# Each failure already includes ~5 min of retries inside the MusicBrainz client.
MAX_CONSECUTIVE_MB_FAILURES = 3

logger = logging.getLogger(__name__)
T = TypeVar("T")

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
    tools_enabled: bool = False  # let the LLM check its candidates (function calling)
    quota_new: int = QUOTA_NEW
    quota_known: int = QUOTA_KNOWN
    on_progress: Callable[..., None] = lambda **_: None  # step, done, total, accepted, target

    def quota(self, category: Category) -> int:
        return self.quota_new if category == "new" else self.quota_known

    def min_total(self) -> int:
        return max(1, round(MIN_SHARE * (self.quota_new + self.quota_known)))


@dataclass
class SelectionResult:
    tracks: list[Accepted]
    stats: GenerationStats
    rejections: list[tuple[int, Rejection]]


class InsufficientTracks(Exception):
    def __init__(
        self,
        count: int,
        stats: GenerationStats,
        rejections: list[tuple[int, Rejection]],
        minimum: int = MIN_TOTAL,
    ):
        super().__init__(f"only {count} valid tracks (minimum {minimum})")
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
    ctx: SelectionContext,
    rec: Recommendation,
    category: Category,
    accepted_mbids: set[str],
    prematched: Track | None = None,
) -> Accepted | Rejection:
    """Check one proposal. `prematched` (from the ListenBrainz lookup) replaces the MusicBrainz search."""
    if prematched is not None:
        artist: ResolvedArtist | None = ResolvedArtist(prematched.artist_mbid, prematched.artist_name)
    else:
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
    track = prematched
    if track is None:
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
        self.tools = ScoutTools(ctx.mb, ctx.lb, ctx.known, ctx.exclusions) if ctx.tools_enabled else None
        self.system = ctx.prompts.system.render(tools=self.tools is not None)
        self.stats = GenerationStats()
        self.accepted: dict[Category, list[Accepted]] = {"new": [], "known": []}
        self.accepted_mbids: set[str] = set()
        self.rejections: list[tuple[int, Rejection]] = []
        self.mb_streak = 0
        self.lookup_enabled = True
        self.topup_used: Counter = Counter()
        self.first_calls = len(_chunks(ctx.new_seeds, SEEDS_PER_CALL)) + bool(ctx.known_artists)

    def report(self, step: str, done: int = 0, total: int = 0) -> None:
        target = self.ctx.quota_new + self.ctx.quota_known
        accepted = min(target, sum(len(v) for v in self.accepted.values()))
        self.ctx.on_progress(step=step, done=done, total=total, accepted=accepted, target=target)

    def under_quota(self, category: Category) -> bool:
        return len(self.accepted[category]) < self.ctx.quota(category)

    def accept(self, a: Accepted) -> None:
        self.accepted[a.category].append(a)
        self.accepted_mbids.add(a.track.artist_mbid)

    def ask(self, user: str) -> list[Recommendation]:
        self.stats.llm_calls += 1
        if self.stats.rounds:
            self.report("replace", self.stats.rounds, MAX_ROUNDS)
        else:
            self.report("ask", self.stats.llm_calls, self.first_calls)
        started = time.monotonic()
        logger.info("LLM call %d started", self.stats.llm_calls)
        try:
            recs = self.ctx.llm.recommend(self.system, user, tools=self.tools)
        except LLMBatchFailed as exc:
            # One request the model cannot answer (e.g. a reasoning loop) must not sink the run:
            # the other requests (and spare known tracks) still fill the playlist.
            self.stats.llm_failed += 1
            logger.warning("LLM call %d skipped: %s", self.stats.llm_calls, exc)
            return []
        finally:
            if self.tools is not None:
                self.stats.tool_calls = self.tools.calls
        self.stats.proposals += len(recs)
        logger.info(
            "LLM call %d: %d proposals in %.0f s", self.stats.llm_calls, len(recs), time.monotonic() - started
        )
        return recs

    def guarded(self, fn: Callable[[], T]) -> T | None:
        """Run one MusicBrainz-backed step; skip it (None) when MusicBrainz is down.

        A skipped proposal is never published, so nothing unverified gets through. Only a
        persistent outage (MAX_CONSECUTIVE_MB_FAILURES in a row) aborts the generation.
        """
        try:
            result = fn()
        except MusicBrainzUnavailable:
            self.stats.mb_unavailable += 1
            self.mb_streak += 1
            logger.warning("MusicBrainz unavailable, skipping a proposal (%d in a row)", self.mb_streak)
            if self.mb_streak >= MAX_CONSECUTIVE_MB_FAILURES:
                raise
            return None
        self.mb_streak = 0
        return result

    def disable_lookup(self, exc: Exception) -> None:
        self.lookup_enabled = False

    def prematch(self, recs: list[Recommendation]) -> list[Track | None]:
        """Resolve every title hint of the batch in one ListenBrainz lookup (first matching hint wins)."""
        found: list[Track | None] = [None] * len(recs)
        if not self.lookup_enabled:
            return found
        owners: list[int] = []
        requests: list[tuple[str, str]] = []
        for i, rec in enumerate(recs):
            if not rec.artist.strip():
                continue
            for hint in rec.titles:
                if hint.title.strip():
                    owners.append(i)
                    requests.append((rec.artist, hint.title))
        for i, track in zip(owners, lookup_tracks(self.ctx.lb, requests, self.disable_lookup)):
            if found[i] is None:
                found[i] = track
        return found

    def check(self, rnd: int, category: Category, recs: list[Recommendation]) -> list[Rejection]:
        rejected = []
        before = sum(len(v) for v in self.accepted.values())
        ordered = _by_confidence(recs)
        for i, (rec, pre) in enumerate(zip(ordered, self.prematch(ordered)), 1):
            self.report("check", i, len(ordered))
            if pre is not None:
                self.stats.lb_matched += 1
            if pre is not None:
                # Confirmed by ListenBrainz: no MusicBrainz call, so it must not reset the outage counter.
                result = validate(self.ctx, rec, category, self.accepted_mbids, pre)
            else:
                result = self.guarded(lambda rec=rec: validate(self.ctx, rec, category, self.accepted_mbids))
            if result is None:
                continue
            if isinstance(result, Accepted):
                self.accept(result)
            else:
                rejected.append(result)
                self.rejections.append((rnd, result))
                self.stats.rejections[result.reason] += 1
        logger.info(
            "Round %d (%s): %d accepted, %d rejected; total new=%d known=%d",
            rnd, category, sum(len(v) for v in self.accepted.values()) - before, len(rejected),
            len(self.accepted["new"]), len(self.accepted["known"]),
        )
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

    def avoid_names(self, category: Category) -> list[str]:
        """Artists the next replacement must not propose.

        New mode also lists every artist rejected in earlier rounds: the prompt only shows the
        current chunk, so without this the model re-proposes them round after round.
        Known mode keeps the same artist on purpose, so its rejections are not listed.
        """
        names = [a.track.artist_name for c in _CATEGORIES for a in self.accepted[c]]
        if category == "new":
            names += [r.rec.artist for _, r in self.rejections if r.category == "new"]
        unique: dict[str, str] = {}
        for name in names:
            if norm_name(name):
                unique.setdefault(norm_name(name), name)
        return list(unique.values())

    def replace(self, pending: dict[Category, list[Rejection]]) -> None:
        for rnd in range(1, MAX_ROUNDS + 1):
            todo = [c for c in _CATEGORIES if self.under_quota(c) and pending[c]]
            # A precise model (e.g. with tools) may propose fewer artists and get none rejected:
            # with nothing to replace, ask for more instead of stopping short of the quota.
            topup = self.under_quota("new") and not pending["new"]
            if not todo and not topup:
                return
            self.stats.rounds = rnd
            nxt: dict[Category, list[Rejection]] = {"new": [], "known": []}
            for category in todo:
                for chunk in _chunks(pending[category], MAX_REPLACEMENTS_PER_CALL):
                    names = self.avoid_names(category)
                    user = render_replacement(self.ctx.prompts, chunk, names, category)
                    nxt[category] += self.check(rnd, category, self.ask(user))
            if topup:
                nxt["new"] += self.check(rnd, "new", self.ask(self.more_prompt()))
            pending = nxt

    def more_prompt(self) -> str:
        """Ask for more new artists, from the seeds that gave the fewest so far."""
        given = Counter(norm_name(a.rec.seed) for a in self.accepted["new"])
        seeds = sorted(
            self.ctx.new_seeds, key=lambda s: (given[norm_name(s)] + self.topup_used[norm_name(s)], s)
        )[:TOPUP_SEEDS]
        for s in seeds:
            self.topup_used[norm_name(s)] += 1
        missing = self.ctx.quota_new - len(self.accepted["new"])
        return render_more(self.ctx.prompts, self.ctx.profile, seeds, self.avoid_names("new"), missing)

    def fallback(self) -> None:
        self.report("fallback")
        for _, rej in self.rejections:
            c, artist = rej.category, rej.artist
            if rej.reason not in _FALLBACK_REASONS or artist is None:
                continue
            if not self.under_quota(c) or artist.mbid in self.accepted_mbids:
                continue
            avoid = _never_played(self.ctx, artist) if c == "known" else (set(), set())
            track = self.guarded(lambda artist=artist, avoid=avoid: popular_track(self.ctx.lb, self.ctx.mb, artist, *avoid))
            if track is not None:
                self.accept(Accepted(c, rej.rec, track, "fallback"))
                self.report("fallback")

    def compose(self) -> list[Accepted]:
        new = _by_confidence(self.accepted["new"], lambda a: a.rec)
        known = _by_confidence(self.accepted["known"], lambda a: a.rec)
        quota_new, quota_known = self.ctx.quota_new, self.ctx.quota_known
        n_new, n_known = min(len(new), quota_new), min(len(known), quota_known)
        spare = quota_new + quota_known - n_new - n_known
        extra_known = min(spare, len(known) - n_known)
        extra_new = min(spare - extra_known, len(new) - n_new)
        return new[: n_new + extra_new] + known[: n_known + extra_known]


def select(ctx: SelectionContext) -> SelectionResult:
    s = _Selection(ctx)
    try:
        s.replace(s.initial())
        s.fallback()
    except Exception as exc:
        # Keep what was learned (stats, rejections) so a failed run still shows its numbers.
        exc.selection_stats = s.stats  # type: ignore[attr-defined]
        exc.selection_rejections = s.rejections  # type: ignore[attr-defined]
        raise
    tracks = s.compose()
    s.stats.accepted = len(tracks)
    s.stats.fallbacks = sum(1 for t in tracks if t.source == "fallback")
    if len(tracks) < ctx.min_total():
        raise InsufficientTracks(len(tracks), s.stats, s.rejections, ctx.min_total())
    ctx.rng.shuffle(tracks)
    return SelectionResult(tracks, s.stats, s.rejections)
