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


def test_cover_is_kept_and_ids_of_another_release_are_dropped(tmp_path):
    from mutagen.flac import FLAC, Picture

    path = minimal_flac(tmp_path / "a.flac")
    audio = FLAC(path)
    cover = Picture()
    cover.type, cover.mime, cover.data = 3, "image/jpeg", b"jpeg"
    audio.add_picture(cover)
    audio["musicbrainz_albumid"] = "other-release"
    audio["musicbrainz_releasetrackid"] = "other-track"
    audio.save()

    write_tags(path, **TAGS)

    audio = FLAC(path)
    assert [p.data for p in audio.pictures] == [b"jpeg"]
    assert "musicbrainz_albumid" not in audio and "musicbrainz_releasetrackid" not in audio


def test_a_broken_file_raises_tag_error_whatever_mutagen_raises(tmp_path, monkeypatch):
    import struct as struct_module

    def broken(*args, **kwargs):
        raise struct_module.error("unpack requires a buffer")

    monkeypatch.setattr(mutagen, "File", broken)
    with pytest.raises(TagError):
        write_tags(minimal_flac(tmp_path / "a.flac"), **TAGS)


RELEASE = {"album_artist": "Blur", "year": 1997, "release_mbid": "rel-1", "release_group_mbid": "rg-1"}
JPEG = b"\xff\xd8\xff cover"


@pytest.mark.parametrize("make", [minimal_flac, minimal_mp3])
def test_release_tags_and_cover_are_written(tmp_path, make):
    from mutagen.flac import FLAC
    from mutagen.id3 import ID3

    path = make(tmp_path / ("a.flac" if make is minimal_flac else "a.mp3"))
    write_tags(path, **TAGS, **RELEASE, cover=lambda: JPEG)

    tags = mutagen.File(path, easy=True)
    assert tags["albumartist"] == ["Blur"] and tags["date"] == ["1997"]
    assert tags["musicbrainz_albumid"] == ["rel-1"] and tags["musicbrainz_releasegroupid"] == ["rg-1"]
    if make is minimal_flac:
        (picture,) = FLAC(path).pictures
    else:
        (picture,) = ID3(path).getall("APIC")
    assert (picture.type, picture.mime, picture.data) == (3, "image/jpeg", JPEG)

    # Tagged again (a restart): the cover is there, nothing is fetched or added twice.
    write_tags(path, **TAGS, **RELEASE, cover=lambda: pytest.fail("fetched again"))


def test_no_cover_found_leaves_the_file_without_one(tmp_path):
    from mutagen.flac import FLAC

    path = minimal_flac(tmp_path / "a.flac")
    write_tags(path, **TAGS, **RELEASE, cover=lambda: None)
    assert FLAC(path).pictures == [] and FLAC(path)["date"] == ["1997"]
