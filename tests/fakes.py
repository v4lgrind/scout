from collections.abc import Callable

from scout.listenbrainz import ListenBrainzError, LookupMatch, PopularRecording
from scout.models import Listen, Recommendation
from scout.musicbrainz import ArtistCandidate, RecordingCandidate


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
    WRITES = ("create_playlist", "replace_playlist_tracks")

    def __init__(
        self,
        popular: dict[str, list[PopularRecording]] | None = None,
        raise_popular: bool = False,
        listens: list[Listen] | None = None,
        listens_error: Exception | None = None,
        write_error: Exception | None = None,
        playlists: dict[str, list[str]] | None = None,
        lookup: dict[tuple[str, str], LookupMatch] | None = None,
        lookup_error: Exception | None = None,
    ):
        self.popular = popular or {}
        self.raise_popular = raise_popular
        self.listens = listens or []
        self.listens_error = listens_error
        self.write_error = write_error
        self.playlists = playlists if playlists is not None else {}  # mbid -> recording mbids
        self.lookup = lookup or {}  # exact (artist, title) -> match
        self.lookup_error = lookup_error
        self.calls: list[tuple] = []

    def write_calls(self) -> list[tuple]:
        return [c for c in self.calls if c[0] in self.WRITES]

    def top_recordings_for_artist(self, artist_mbid: str) -> list[PopularRecording]:
        self.calls.append(("top_recordings_for_artist", artist_mbid))
        if self.raise_popular:
            raise ListenBrainzError("boom")
        return self.popular.get(artist_mbid, [])

    def lookup_recordings(self, items: list[tuple[str, str]]) -> list[LookupMatch | None]:
        self.calls.append(("lookup_recordings", list(items)))
        if self.lookup_error is not None:
            raise self.lookup_error
        return [self.lookup.get(item) for item in items]

    def get_listens(self, user: str, max_ts: int | None = None, count: int = 1000) -> list[Listen]:
        self.calls.append(("get_listens", user, max_ts))
        if self.listens_error is not None:
            raise self.listens_error
        older = [x for x in self.listens if max_ts is None or x.listened_at < max_ts]
        return sorted(older, key=lambda x: -x.listened_at)[:count]

    def create_playlist(self, title: str, description: str, recording_mbids: list[str]) -> str:
        self.calls.append(("create_playlist", title, description, list(recording_mbids)))
        if self.write_error is not None:
            raise self.write_error
        mbid = f"playlist-{len(self.playlists) + 1}"
        self.playlists[mbid] = list(recording_mbids)
        return mbid

    def playlist_track_count(self, playlist_mbid: str) -> int | None:
        self.calls.append(("playlist_track_count", playlist_mbid))
        tracks = self.playlists.get(playlist_mbid)
        return None if tracks is None else len(tracks)

    def replace_playlist_tracks(self, playlist_mbid: str, recording_mbids: list[str]) -> None:
        self.calls.append(("replace_playlist_tracks", playlist_mbid, list(recording_mbids)))
        if self.write_error is not None:
            raise self.write_error
        self.playlists[playlist_mbid] = list(recording_mbids)


class FakeLLM:
    model = "fake-model"

    def __init__(
        self,
        responses: list[list[Recommendation]] | Callable[[str, str], list[Recommendation]],
    ):
        self.responses = responses if callable(responses) else list(responses)
        self.calls: list[tuple[str, str]] = []

    def recommend(self, system: str, user: str, tools=None) -> list[Recommendation]:
        self.calls.append((system, user))
        self.tools = tools
        if callable(self.responses):
            return self.responses(system, user)
        return self.responses.pop(0)
