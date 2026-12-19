"""Choose which Soulseek files to try for a track: right song, good quality, best peers first."""

from __future__ import annotations

import re

from scout.normalize import fold_text, is_variant, version_tails, words
from scout.slskd import SlskdFile

MAX_CANDIDATES = 3
MIN_MP3_BITRATE = 256
MAX_DURATION_GAP_S = 10
# What separates the main artist from guests in a credit ("A feat. B", "A & B", "A x B").
_CREDIT_SEPARATOR = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|&|x|vs\.?|with)\s+|,", re.IGNORECASE)
_QUALITY_RANK = {"flac": 0, "mp3": 1}
_BRACKETS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_GUESTS = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+", re.IGNORECASE)


def main_artist(credit: str) -> str:
    return _CREDIT_SEPARATOR.split(credit, maxsplit=1)[0]


def _core_title(title: str) -> str:
    """The title to look for: without brackets and guests, except when the brackets name the
    wanted version ("Intro (Fred Falke remix)" must not match the original "Intro")."""
    if is_variant(title):
        return title
    without_brackets = _BRACKETS.sub(" ", title)
    core = _GUESTS.split(without_brackets, maxsplit=1)[0]
    return core if words(core) else title  # "(Untitled)" keeps its brackets


def _title_words(title: str) -> set[str]:
    return words(_core_title(title))


def _artist_words(credit: str) -> set[str]:
    found = words(main_artist(credit))
    return found - {"the"} or found  # "The Beatles" is often filed as "Beatles"


def search_text(artist: str, title: str) -> str:
    """What to type in Soulseek: main artist and title, without guests, brackets or punctuation."""
    return f"{fold_text(main_artist(artist))} {fold_text(_core_title(title))}"


def _basename(path: str) -> str:
    return re.split(r"[\\/]", path)[-1].rsplit(".", 1)[0]


def _quality_ok(file: SlskdFile) -> bool:
    if file.extension == "flac":
        return True
    return file.extension == "mp3" and (file.bit_rate or 0) >= MIN_MP3_BITRATE


def _folder(path: str) -> str:
    parts = re.split(r"[\\/]", path)
    return parts[-2] if len(parts) > 1 else ""


def _same_version(title: str, name: str) -> bool:
    """Each version the title names ("Fred Falke remix") is named by a version part of the file."""
    found = version_tails(name)
    return bool(found) and all(any(wanted <= tail for tail in found) for wanted in version_tails(title))


def _matches(file: SlskdFile, artist: str, title: str, duration_s: int | None) -> bool:
    name = _basename(file.filename)
    title_words, artist_words = _title_words(title), _artist_words(artist)
    if not title_words or not artist_words:
        return False  # a name made only of punctuation would match anything
    if not title_words <= words(name) or not artist_words <= words(file.filename):
        return False
    wanted_variant = is_variant(title)
    if wanted_variant and not _same_version(title, name):
        return False  # the original, or another remix, when a remix was asked for
    if not wanted_variant and is_variant(name, title_words):
        return False
    duration_unknown = not (duration_s and file.length_s)
    if duration_unknown:
        # Without a duration, a live album's untagged tracks are only told apart by their folder.
        return wanted_variant or not is_variant(_folder(file.filename))
    return abs(duration_s - file.length_s) <= MAX_DURATION_GAP_S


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
