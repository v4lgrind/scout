from collections.abc import Callable

from music_recommander.listenbrainz import ListenBrainzError, PopularRecording
from music_recommander.models import Recommendation
from music_recommander.musicbrainz import ArtistCandidate, RecordingCandidate


class FakeMB:
    def __init__(
        self,
        artists: dict[str, list[ArtistCandidate]] | None = None,
        recordings: dict[tuple[str, str], list[RecordingCandidate]] | None = None,
        browse: dict[str, list[RecordingCandidate]] | None = None,
    ):
        self.artists = artists or {}
        self.recordings = recordings or {}
        self.browse = browse or {}
        self.calls: list[tuple] = []

    def search_artists(self, name: str, limit: int = 10) -> list[ArtistCandidate]:
        self.calls.append(("search_artists", name))
        return self.artists.get(name, [])

    def search_recordings(
        self, artist_mbid: str, title: str, limit: int = 10
    ) -> list[RecordingCandidate]:
        self.calls.append(("search_recordings", artist_mbid, title))
        return self.recordings.get((artist_mbid, title), [])

    def browse_recordings(
        self, artist_mbid: str, limit: int = 100
    ) -> list[RecordingCandidate]:
        self.calls.append(("browse_recordings", artist_mbid))
        return self.browse.get(artist_mbid, [])


class FakeLB:
    def __init__(
        self,
        popular: dict[str, list[PopularRecording]] | None = None,
        raise_popular: bool = False,
    ):
        self.popular = popular or {}
        self.raise_popular = raise_popular
        self.calls: list[tuple] = []

    def top_recordings_for_artist(self, artist_mbid: str) -> list[PopularRecording]:
        self.calls.append(("top_recordings_for_artist", artist_mbid))
        if self.raise_popular:
            raise ListenBrainzError("boom")
        return self.popular.get(artist_mbid, [])


class FakeLLM:
    def __init__(
        self,
        responses: list[list[Recommendation]] | Callable[[str, str], list[Recommendation]],
    ):
        self.responses = responses if callable(responses) else list(responses)
        self.calls: list[tuple[str, str]] = []

    def recommend(self, system: str, user: str) -> list[Recommendation]:
        self.calls.append((system, user))
        if callable(self.responses):
            return self.responses(system, user)
        return self.responses.pop(0)
