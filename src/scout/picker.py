"""Choose which Soulseek files to try for a track: right song, good quality, best peers first."""

from __future__ import annotations

import re

from scout.normalize import is_variant, norm_name, norm_title, words
from scout.slskd import SlskdFile

MAX_CANDIDATES = 3
MIN_MP3_BITRATE = 256
MAX_DURATION_GAP_S = 10
# What separates the main artist from guests in a credit ("A feat. B", "A & B", "A x B").
_CREDIT_SEPARATOR = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|&|x|vs\.?|with)\s+|,", re.IGNORECASE)
_QUALITY_RANK = {"flac": 0, "mp3": 1}


def main_artist(credit: str) -> str:
    return _CREDIT_SEPARATOR.split(credit, maxsplit=1)[0]


def _core_title(title: str) -> str:
    """The title to look for: without brackets, except when they name the wanted version
    ("Intro (Fred Falke remix)" must not match the original "Intro")."""
    return norm_name(title) if is_variant(title) else norm_title(title)


def _title_words(title: str) -> set[str]:
    return words(_core_title(title)) or words(title)  # "(Untitled)" keeps its brackets


def _artist_words(credit: str) -> set[str]:
    return words(norm_name(main_artist(credit))) or words(credit)


def search_text(artist: str, title: str) -> str:
    """What to type in Soulseek: main artist and title, without guests, brackets or punctuation."""
    return f"{norm_name(main_artist(artist))} {_core_title(title)}"


def _basename(path: str) -> str:
    return re.split(r"[\\/]", path)[-1].rsplit(".", 1)[0]


def _quality_ok(file: SlskdFile) -> bool:
    if file.extension == "flac":
        return True
    return file.extension == "mp3" and (file.bit_rate or 0) >= MIN_MP3_BITRATE


def _matches(file: SlskdFile, artist: str, title: str, duration_s: int | None) -> bool:
    name = _basename(file.filename)
    if not _title_words(title) <= words(name) or not _artist_words(artist) <= words(file.filename):
        return False
    if is_variant(name) and not is_variant(title):
        return False
    duration_unknown = not (duration_s and file.length_s)
    return duration_unknown or abs(duration_s - file.length_s) <= MAX_DURATION_GAP_S


def candidates(files: list[SlskdFile], artist: str, title: str, duration_s: int | None) -> list[SlskdFile]:
    """Up to 3 files to try in order: FLAC before MP3 ≥ 256 kbps, then free slot, short queue,
    fast peer; one file per peer, so a peer that fails does not use up every attempt."""
    usable = [
        f for f in files
        if not f.locked and _quality_ok(f) and _matches(f, artist, title, duration_s)
    ]
    usable.sort(key=lambda f: (_QUALITY_RANK[f.extension], not f.free_slot, f.queue_length, -f.upload_speed))
    chosen: list[SlskdFile] = []
    for f in usable:
        if f.username not in {c.username for c in chosen}:
            chosen.append(f)
        if len(chosen) == MAX_CANDIDATES:
            break
    return chosen
