"""Resolve LLM proposals to MusicBrainz artists and recordings."""

import logging
import re
from collections import defaultdict
from collections.abc import Callable

from .listenbrainz import ListenBrainzClient, ListenBrainzError, LookupMatch
from .models import ResolvedArtist, TitleHint, Track
from .musicbrainz import MusicBrainzClient
from .normalize import is_variant, norm_name, norm_title, same_title

logger = logging.getLogger(__name__)

_DECADE = re.compile(r"(\d{4})'?s", re.IGNORECASE)


def _decade_start(decade: str) -> int | None:
    m = _DECADE.fullmatch(decade.strip())
    return int(m.group(1)) if m else None


def resolve_artist(
    mb: MusicBrainzClient, name: str, country: str, decade: str
) -> ResolvedArtist | None:
    wanted = norm_name(name)
    if not wanted:
        return None
    matches = [
        c
        for c in mb.search_artists(name)
        if norm_name(c.name) == wanted or wanted in {norm_name(a) for a in c.aliases}
    ]
    if not matches:
        return None
    start = _decade_start(decade)

    def key(c) -> tuple[int, int]:
        points = 0
        if country and c.country == country.upper():
            points += 2
        if (
            start is not None
            and c.begin_year is not None
            and c.begin_year <= start + 9
            and (c.end_year is None or c.end_year >= start)
        ):
            points += 1
        return (points, c.score)

    best = max(matches, key=key)  # max keeps the first of equal keys
    return ResolvedArtist(best.mbid, best.name)


def resolve_title(
    mb: MusicBrainzClient, artist: ResolvedArtist, titles: list[TitleHint]
) -> Track | None:
    for hint in titles:
        wanted = norm_title(hint.title)
        if not wanted:
            continue
        matches = [
            r
            for r in mb.search_recordings(artist.mbid, hint.title)
            if same_title(r.title, hint.title) and artist.mbid in r.artist_mbids
        ]
        if not matches:
            continue
        album = norm_title(hint.album) if hint.album else ""
        on_album = [
            r
            for r in matches
            if album and album in {norm_title(t) for t in r.release_titles}
        ]
        best = max(on_album or matches, key=lambda r: r.score)
        return Track(artist.mbid, artist.name, best.mbid, best.title)
    return None


def popular_track(
    lb: ListenBrainzClient,
    mb: MusicBrainzClient,
    artist: ResolvedArtist,
    exclude_mbids: set[str],
    exclude_titles: set[str],
) -> Track | None:
    try:
        popular = lb.top_recordings_for_artist(artist.mbid)
    except ListenBrainzError:
        popular = []
    for p in popular:
        # Scout picks this title itself: never a remix or a live version.
        if is_variant(p.title):
            continue
        if p.recording_mbid not in exclude_mbids and norm_title(p.title) not in exclude_titles:
            return Track(artist.mbid, artist.name, p.recording_mbid, p.title)

    groups: dict[str, list] = defaultdict(list)  # insertion order = first seen
    for r in mb.browse_recordings(artist.mbid):
        n = norm_title(r.title)
        if not is_variant(r.title) and n not in exclude_titles and r.mbid not in exclude_mbids:
            groups[n].append(r)
    if not groups:
        return None
    best = max(groups.values(), key=len)  # max keeps the first of equal sizes
    return Track(artist.mbid, artist.name, best[0].mbid, best[0].title)


def _confirms(match: LookupMatch | None, artist: str, title: str) -> bool:
    """The lookup is fuzzy: keep only an answer naming the requested song by the requested artist."""
    if match is None:
        return False
    wanted = norm_title(title)
    # norm_name drops "feat. ...", so an "A feat. B" credit confirms a request for "A".
    return (
        wanted != ""
        and norm_name(artist) != ""
        and same_title(match.recording_name, title)
        and norm_name(match.artist_credit_name) == norm_name(artist)
    )


def lookup_tracks(
    lb: ListenBrainzClient,
    requests: list[tuple[str, str]],
    on_error: Callable[[Exception], None] | None = None,
) -> list[Track | None]:
    """Resolve (artist, title) pairs in one ListenBrainz lookup; None where not confirmed.

    Never raises: a ListenBrainz failure yields all None (and calls `on_error`).
    """
    if not requests:
        return []
    try:
        matches = lb.lookup_recordings(requests)
    except (ListenBrainzError, ValueError, TypeError) as exc:  # malformed body: same as unavailable
        logger.warning("ListenBrainz lookup failed, using MusicBrainz only: %s", exc)
        if on_error is not None:
            on_error(exc)
        return [None] * len(requests)
    out: list[Track | None] = []
    for i, (artist, title) in enumerate(requests):
        m = matches[i] if i < len(matches) else None
        if m is not None and _confirms(m, artist, title):
            out.append(Track(m.artist_mbids[0], m.artist_credit_name, m.recording_mbid, m.recording_name))
        else:
            out.append(None)
    return out
