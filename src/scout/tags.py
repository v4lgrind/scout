"""Rewrite a downloaded file's tags from MusicBrainz, so Jellyfin files it like the playlist says."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC
from mutagen.mp3 import MP3


class TagError(Exception):
    pass


_OTHER_RELEASE = (
    "musicbrainz_albumid", "musicbrainz_albumartistid", "musicbrainz_releasetrackid", "musicbrainz_releasegroupid",
)
_FRONT_COVER = 3


def write_tags(
    path: Path,
    artist: str,
    title: str,
    album: str | None,
    recording_mbid: str,
    artist_mbid: str,
    album_artist: str | None = None,
    year: int | None = None,
    release_mbid: str | None = None,
    release_group_mbid: str | None = None,
    cover: Callable[[], bytes | None] = lambda: None,
) -> None:
    """Set artist, title, album and MusicBrainz ids; other tags (genre…) are kept. ``cover`` is
    called only when the file has no picture."""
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
            for stale in _OTHER_RELEASE:  # they would name the release the file came from
                if stale in audio:
                    del audio[stale]
            release = {
                "albumartist": album_artist,
                "date": str(year) if year else None,
                "musicbrainz_albumid": release_mbid,
                "musicbrainz_releasegroupid": release_group_mbid,
            }
            for key, value in release.items():
                if value:
                    audio[key] = value
        audio["musicbrainz_trackid"] = recording_mbid  # Picard's name for the recording MBID
        if artist_mbid:
            audio["musicbrainz_artistid"] = artist_mbid
        audio.save()
        _add_cover(path, cover)
    except Exception as exc:  # files come from strangers: a broken one must not stop the pass
        raise TagError(f"could not tag {path.name}: {exc}") from exc


def _add_cover(path: Path, cover: Callable[[], bytes | None]) -> None:
    """Embed the front cover in a FLAC or MP3 file that has no picture."""
    audio = mutagen.File(path)
    if isinstance(audio, FLAC):
        has_picture = bool(audio.pictures)
    elif isinstance(audio, MP3):
        has_picture = bool(audio.tags.getall("APIC"))
    else:
        return
    data = None if has_picture else cover()
    if not data:
        return
    mime = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
    if isinstance(audio, FLAC):
        picture = Picture()
        picture.type, picture.mime, picture.data = _FRONT_COVER, mime, data
        audio.add_picture(picture)
    else:
        audio.tags.add(APIC(encoding=3, mime=mime, type=_FRONT_COVER, desc="Cover", data=data))
    audio.save()
