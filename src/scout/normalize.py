"""Name and title normalization used to compare artists and tracks across sources.

Unicode letters and digits of every script are kept, so non-Latin names stay distinct.
A name made only of punctuation falls back to its casefolded raw form; only a blank
input normalizes to "" (callers never store or compare "").
"""

import re
import unicodedata

_FEAT = re.compile(r"\b(feat\.?|ft\.?|featuring)\b")
_GROUPS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_SUFFIX_WORDS = re.compile(r"\b(remaster\w*|version|edit|mono|stereo|live|mix|demo)\b")
_LAST_DASH = re.compile(r"(.*) [-–—] (.*)", re.DOTALL)  # greedy: splits on the last dash
_NON_WORD = re.compile(r"[\W_]+")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.casefold().replace("&", " and ")
    return s.replace("'", "").replace("’", "").replace("`", "")


def _clean(s: str) -> str:
    s = _FEAT.split(s, maxsplit=1)[0]
    return _NON_WORD.sub(" ", s).strip()


def norm_name(s: str) -> str:
    return _clean(_fold(s)).removeprefix("the ") or s.strip().casefold()


def norm_title(s: str) -> str:
    raw = s
    s = _GROUPS.sub(" ", s)
    m = _LAST_DASH.fullmatch(s)
    if m and _SUFFIX_WORDS.search(m.group(2).casefold()):
        s = m.group(1)
    return _clean(_fold(s)) or raw.strip().casefold()


def same_title(a: str, b: str) -> bool:
    """Whether two titles name the same song.

    Normally the bracketed part is ignored ("Grey (Original Mix)" = "Grey"), but it can be part
    of the real title, written without brackets elsewhere: "21st Century (Digital Boy)" is also
    the same as "21st Century Digital Boy".
    """
    short_a, short_b = norm_title(a), norm_title(b)
    if short_a and short_a == short_b:
        return True
    full_a, full_b = _clean(_fold(a)), _clean(_fold(b))
    return full_a != "" and full_a == full_b


# A bracketed part or a " - " suffix naming another version of the song.
_VARIANT = re.compile(
    r"\b(remix|rmx|rework|bootleg|live|acoustic|unplugged|instrumental|karaoke|a ?cappella|acapella"
    r"|demo|cover|sped up|slowed|nightcore|reverb)\b"
    r"|\b(?<!original )(club|extended|dub) mix\b"
)


# Letters NFKD leaves whole; only used by words(), so stored normalized keys do not change.
_EXTRA_FOLDS = str.maketrans({"ø": "o", "ł": "l", "đ": "d", "æ": "ae", "œ": "oe", "ß": "ss", "$": "s"})


def fold_text(s: str) -> str:
    """A free text (a file path, a name) folded like names, in order, with "feat." parts kept."""
    return " ".join(_NON_WORD.sub(" ", _fold(s.casefold().translate(_EXTRA_FOLDS))).split())


def words(s: str) -> set[str]:
    return set(fold_text(s).split())


def _tails(title: str) -> list[str]:
    """The bracketed parts and the part after the last " - ", where a version is named."""
    parts = re.findall(r"\(([^)]*)\)|\[([^\]]*)\]", title)
    tails = [a or b for a, b in parts]
    m = _LAST_DASH.fullmatch(title)
    if m:
        tails.append(m.group(2))
    return tails


def _names_version(tail: str) -> bool:
    return bool(_VARIANT.search(_fold(tail.replace("_", " "))))


def version_tails(title: str) -> list[set[str]]:
    """The words of each part of ``title`` that names a version ("Intro (X remix)" → {x, remix})."""
    return [words(tail) for tail in _tails(title) if _names_version(tail)]


def is_variant(title: str, title_words: set[str] | None = None) -> bool:
    """Whether a title names a remix, live or other alternate version ("Song (X Remix)",
    "Song - Live"), not the original. "Original Mix", remasters and radio edits are originals.

    With ``title_words`` (a file name checked against a wanted title), a part that is exactly the
    wanted title is not a version: "01 - Live Forever" is the song "Live Forever"."""
    return any(
        _names_version(tail) for tail in _tails(title) if title_words is None or words(tail) != title_words
    )
