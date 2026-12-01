from collections import Counter
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

Category = Literal["new", "known"]
RejectReason = Literal[
    "artist_not_found",
    "title_not_found",
    "known_artist",
    "already_played",
    "recently_suggested",
    "duplicate",
    "not_requested",
]


class TitleHint(BaseModel):
    title: str
    album: str = ""


class Recommendation(BaseModel):
    seed: str
    artist: str
    country: str = ""
    active_decade: str = ""
    titles: list[TitleHint] = Field(default_factory=list, max_length=2)
    reason: str = ""
    confidence: Literal["high", "medium", "low"] = "medium"


class RecommendationList(BaseModel):
    recommendations: list[Recommendation]


@dataclass(frozen=True)
class ArtistCount:
    name: str
    mbid: str | None
    count: int


@dataclass(frozen=True)
class Listen:
    listened_at: int
    artist_credit: str
    track_name: str
    recording_mbid: str | None
    artists: tuple[tuple[str | None, str], ...]  # (artist_mbid, name)


@dataclass(frozen=True)
class ResolvedArtist:
    mbid: str
    name: str


@dataclass(frozen=True)
class Track:
    artist_mbid: str
    artist_name: str
    recording_mbid: str
    title: str


@dataclass(frozen=True)
class LibTrack:
    title: str
    artists: tuple[str, ...]
    path: str
    recording_mbid: str | None
    favorite: bool
    item_id: str = ""  # Jellyfin id: changes when the file moves, never stored


@dataclass
class Accepted:
    category: Category
    rec: Recommendation
    track: Track
    source: Literal["llm", "fallback"]


@dataclass
class Rejection:
    category: Category
    rec: Recommendation
    reason: RejectReason
    artist: ResolvedArtist | None = None  # set when the artist itself passed checks


@dataclass
class GenerationStats:
    proposals: int = 0
    accepted: int = 0
    fallbacks: int = 0
    llm_calls: int = 0
    tool_calls: int = 0  # check_artists / check_recordings calls made by the LLM
    llm_failed: int = 0  # requests skipped because the model failed them twice
    rounds: int = 0
    mb_unavailable: int = 0  # proposals skipped because MusicBrainz did not answer
    lb_matched: int = 0  # proposals resolved by the ListenBrainz lookup (no MusicBrainz search)
    rejections: Counter = field(default_factory=Counter)  # RejectReason -> count
