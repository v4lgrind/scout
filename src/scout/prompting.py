from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from jinja2 import Environment, StrictUndefined, Template

from scout.models import ArtistCount, Category, Rejection, RejectReason
from scout.normalize import norm_name

REASON_TEXT: dict[RejectReason, str] = {
    "artist_not_found": "artist not found in MusicBrainz",
    "title_not_found": "title not found for this artist",
    "known_artist": "listener already knows this artist",
    "already_played": "listener already played this track",
    "recently_suggested": "artist was suggested recently",
    "duplicate": "artist already in this week's playlist",
    "not_requested": "artist was not in the requested list",
}

DEFAULT_VERSION = "v2"
_MAX_RECENT = 50
_MAX_ALLTIME = 30


@dataclass
class Prompts:
    version: str
    system: Template
    new_artists: Template
    known_artists: Template
    replacement: Template
    more_artists: Template


@dataclass
class Profile:
    recent_top: list[ArtistCount]
    alltime_top: list[ArtistCount]
    successes: list[str]
    excluded: list[str]


def load_prompts(prompt_dir: Path | None = None) -> Prompts:
    base = prompt_dir if prompt_dir is not None else Path(str(resources.files("scout") / "prompts" / DEFAULT_VERSION))
    env = Environment(undefined=StrictUndefined, autoescape=False, trim_blocks=True, lstrip_blocks=True)

    def tpl(name: str) -> Template:
        return env.from_string((base / f"{name}.j2").read_text(encoding="utf-8"))

    return Prompts(
        version=(base / "VERSION").read_text(encoding="utf-8").strip(),
        system=tpl("system"),
        new_artists=tpl("new_artists"),
        known_artists=tpl("known_artists"),
        replacement=tpl("replacement"),
        more_artists=tpl("more_artists"),
    )


def _unique(names: list[str], skip: set[str] = frozenset(), limit: int | None = None) -> list[str]:
    """Names once each (by normalized name, first kept), without those in ``skip``."""
    out: list[str] = []
    seen = set(skip)
    for name in names:
        key = norm_name(name)
        if key and key not in seen:
            seen.add(key)
            out.append(name)
            if limit is not None and len(out) >= limit:
                break
    return out


def _profile_vars(profile: Profile) -> dict[str, str]:
    """The listener profile, without duplicates: the same artist can be listed under several
    credits, and the "already knows" hint skips the artists already named as favourites."""
    counts: dict[str, int] = {}
    for a in profile.recent_top:
        counts.setdefault(norm_name(a.name), a.count)
    recent = _unique([a.name for a in profile.recent_top], limit=_MAX_RECENT)
    alltime = _unique([a.name for a in profile.alltime_top], limit=_MAX_ALLTIME)
    shown = {norm_name(n) for n in recent + alltime}
    return {
        "recent_top_artists": ", ".join(f"{n} ({counts[norm_name(n)]})" for n in recent),
        "alltime_top_artists": ", ".join(alltime),
        "successes": ", ".join(_unique(profile.successes)) or "none yet",
        "excluded_artists": ", ".join(_unique(profile.excluded, shown)),
    }


def render_new(p: Prompts, profile: Profile, seeds: list[str]) -> str:
    return p.new_artists.render(**_profile_vars(profile), seeds=", ".join(seeds)).rstrip("\n")


def render_known(p: Prompts, artists: list[tuple[str, list[str]]]) -> str:
    items = [{"name": n, "played": "; ".join(t) or "none"} for n, t in artists]
    return p.known_artists.render(artists=items).rstrip("\n")


def render_replacement(
    p: Prompts, rejected: list[Rejection], accepted_artists: list[str], category: Category
) -> str:
    items = [
        {
            "seed": r.rec.seed,
            "artist": r.rec.artist,
            "titles": " / ".join(t.title for t in r.rec.titles) or "(no title)",
            "reason": REASON_TEXT[r.reason],
        }
        for r in rejected
    ]
    legend = ", ".join(f'"{v}"' for v in REASON_TEXT.values())
    return p.replacement.render(
        rejected=items,
        reasons_legend=legend,
        known_mode=category == "known",
        accepted_artists=", ".join(accepted_artists),
    ).rstrip("\n")


def render_more(p: Prompts, profile: Profile, seeds: list[str], proposed: list[str], missing: int) -> str:
    """Ask for more new artists when the quota is not met and nothing is left to replace."""
    return p.more_artists.render(
        **_profile_vars(profile),
        seeds=", ".join(seeds),
        proposed=", ".join(proposed) or "none",
        missing=missing,
    )
