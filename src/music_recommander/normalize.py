"""Name and title normalization used to compare artists and tracks across sources."""

import re
import unicodedata

_FEAT = re.compile(r"\b(feat\.?|ft\.?|featuring)\b")
_GROUPS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_SUFFIX_WORDS = re.compile(r"remaster|version|edit|mono|stereo|live|mix|demo")
_NON_ALNUM = re.compile(r"[^0-9a-z]+")


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.casefold().replace("&", " and ")
    return s.replace("'", "").replace("’", "").replace("`", "")


def _clean(s: str) -> str:
    s = _FEAT.split(s, maxsplit=1)[0]
    return _NON_ALNUM.sub(" ", s).strip()


def norm_name(s: str) -> str:
    return _clean(_fold(s)).removeprefix("the ")


def norm_title(s: str) -> str:
    s = _GROUPS.sub(" ", s)
    head, sep, tail = s.rpartition(" - ")
    if sep and _SUFFIX_WORDS.search(tail.casefold()):
        s = head
    return _clean(_fold(s))
