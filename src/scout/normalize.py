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
