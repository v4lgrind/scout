import struct

import mutagen
import pytest
from mutagen.easyid3 import EasyID3

from scout.tags import TagError, write_tags


def minimal_flac(path):
    """A FLAC file with only its STREAMINFO block: enough for mutagen to read and tag it."""
    sample_rate, channels, bits, samples = 44100, 2, 16, 44100
    packed = (sample_rate << 44) | ((channels - 1) << 41) | ((bits - 1) << 36) | samples
    info = struct.pack(">HH", 4096, 4096) + b"\0" * 6 + packed.to_bytes(8, "big") + b"\0" * 16
    path.write_bytes(b"fLaC" + bytes([0x80]) + len(info).to_bytes(3, "big") + info)
    return path


def minimal_mp3(path):
    """One MPEG-1 Layer III frame (128 kbps, 44.1 kHz) without any ID3 tag."""
    frame = bytes([0xFF, 0xFB, 0x90, 0x00]) + b"\0" * 413
    path.write_bytes(frame * 3)
    return path


TAGS = {"artist": "Blur", "title": "Song 2", "album": "Blur", "recording_mbid": "rec-1", "artist_mbid": "art-1"}


def test_flac_gets_musicbrainz_tags_and_keeps_others(tmp_path):
    path = minimal_flac(tmp_path / "a.flac")
    audio = mutagen.File(path)
    audio["genre"] = "Britpop"
    audio["artist"] = "blur (wrong case)"
    audio.save()

    write_tags(path, **TAGS)

    tags = mutagen.File(path)
    assert tags["artist"] == ["Blur"] and tags["title"] == ["Song 2"] and tags["album"] == ["Blur"]
    assert tags["musicbrainz_trackid"] == ["rec-1"] and tags["musicbrainz_artistid"] == ["art-1"]
    assert tags["genre"] == ["Britpop"]


def test_mp3_without_tags_gets_id3(tmp_path):
    path = minimal_mp3(tmp_path / "a.mp3")
    write_tags(path, **TAGS)
    tags = EasyID3(path)
    assert tags["artist"] == ["Blur"] and tags["musicbrainz_trackid"] == ["rec-1"]


def test_unknown_album_is_left_as_it_was(tmp_path):
    path = minimal_flac(tmp_path / "a.flac")
    audio = mutagen.File(path)
    audio["album"] = "From the file"
    audio.save()
    write_tags(path, **{**TAGS, "album": None})
    assert mutagen.File(path)["album"] == ["From the file"]


def test_not_audio_raises_tag_error(tmp_path):
    path = tmp_path / "a.flac"
    path.write_bytes(b"not audio")
    with pytest.raises(TagError):
        write_tags(path, **TAGS)
