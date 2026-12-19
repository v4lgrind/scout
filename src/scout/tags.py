"""Rewrite a downloaded file's tags from MusicBrainz, so Jellyfin files it like the playlist says."""

from __future__ import annotations

from pathlib import Path

import mutagen


class TagError(Exception):
    pass


def write_tags(
    path: Path, artist: str, title: str, album: str | None, recording_mbid: str, artist_mbid: str
) -> None:
    """Set artist, title, album and MusicBrainz ids; other tags (cover, genre…) are kept."""
    try:
        audio = mutagen.File(path, easy=True)
        if audio is None:
            raise TagError(f"not an audio file mutagen can tag: {path.name}")
        if audio.tags is None:
            audio.add_tags()
        audio["artist"] = artist
        audio["title"] = title
        if album:
            audio["album"] = album
        audio["musicbrainz_trackid"] = recording_mbid  # Picard's name for the recording MBID
        if artist_mbid:
            audio["musicbrainz_artistid"] = artist_mbid
        audio.save()
    except mutagen.MutagenError as exc:
        raise TagError(f"could not tag {path.name}: {exc}") from exc
