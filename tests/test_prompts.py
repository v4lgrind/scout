from scout.models import ArtistCount, Recommendation, Rejection, TitleHint
from scout.prompting import (
    REASON_TEXT,
    Profile,
    load_prompts,
    render_known,
    render_new,
    render_replacement,
)


def rej(reason="already_played", titles=("Song",)):
    rec = Recommendation(seed="Seed", artist="Band", titles=[TitleHint(title=t) for t in titles])
    return Rejection("known", rec, reason)


def test_load_prompts_version():
    assert load_prompts().version == "v2"


def test_v1_prompts_stay_loadable_for_comparison():
    from importlib import resources
    from pathlib import Path

    assert load_prompts(Path(str(resources.files("scout") / "prompts" / "v1"))).version == "v1"


def test_system_prompt_lets_the_model_skip_instead_of_deliberating():
    s = load_prompts().system.render()
    assert "In discovery tasks, do not recommend a seed artist" in s
    assert "drop it and pick" in s and "Never deliberate" in s
    assert "check_artists" not in s


def test_system_prompt_asks_for_one_batch_check_when_tools_are_on():
    s = load_prompts().system.render(tools=True)
    assert "ONE check_artists call" in s and "ONE check_recordings call" in s
    assert "reply with the single word DONE" in s


def test_new_artists_prompt_allows_fewer_than_three():
    out = render_new(load_prompts(), Profile([], [], [], ["Muse"]), ["Radiohead"])
    assert "up to 3 artists" in out and "Fewer is fine" in out
    assert "a hint, not a complete list" in out


def test_render_new_contains_seeds_and_exclusions():
    p = load_prompts()
    profile = Profile(
        recent_top=[ArtistCount("Portishead", None, 42)],
        alltime_top=[ArtistCount("Blur", None, 9)],
        successes=[],
        excluded=["Muse", "Oasis"],
    )
    out = render_new(p, profile, ["Radiohead", "Björk"])
    assert "SEEDS: Radiohead, Björk" in out
    assert "Muse, Oasis" in out
    assert "Portishead (42)" in out
    assert "none yet" in out


def test_render_new_limits():
    p = load_prompts()
    many = [ArtistCount(f"A{i}", None, 1) for i in range(100)]
    out = render_new(p, Profile(many, many, ["Win"], []), ["S"])
    assert "A49 (1)" in out and "A50 (1)" not in out
    assert "A29" in out.split("All-time favourites:")[1] and "A30," not in out.split("All-time favourites:")[1]


def test_render_known():
    out = render_known(load_prompts(), [("Blur", ["Parklife", "Song 2"]), ("Muse", [])])
    assert "- Blur — already played: Parklife; Song 2" in out
    assert "- Muse — already played: none" in out
    assert 'Set both "seed" and "artist"' in out


def test_render_replacement_known_mode():
    out = render_replacement(load_prompts(), [rej()], ["Other"], "known")
    assert "keep the same artist" in out
    assert "seed: Seed | proposed: Band — Song | rejected because: listener already played this track" in out
    assert '"listener already played this track"' in out
    assert out.rstrip().endswith("Other")


def test_render_replacement_new_mode_no_titles():
    out = render_replacement(load_prompts(), [rej("artist_not_found", ())], [], "new")
    assert "keep the same artist" not in out
    assert "(no title)" in out
    assert all(v in out for v in REASON_TEXT.values())


def test_replacement_known_mode_allows_same_artist():
    known = render_replacement(load_prompts(), [rej()], ["Other"], "known")
    assert "rejected artist" not in known
    assert "Do not use any of these accepted artists:\nOther" in known
    new = render_replacement(load_prompts(), [rej()], ["Other"], "new")
    assert "Do not reuse any rejected artist or any of these artists (accepted, or rejected in an earlier round):\nOther" in new


def test_profile_lists_have_no_duplicates_and_the_hint_skips_favourites():
    profile = Profile(
        recent_top=[ArtistCount("AllttA", "a1", 25), ArtistCount("Alltta", "a2", 3), ArtistCount("Logic", None, 23)],
        alltime_top=[ArtistCount("Logic", None, 9), ArtistCount("Logic", "l2", 2), ArtistCount("Daft Punk", None, 8)],
        successes=[],
        excluded=["Logic", "Daft Punk", "Muse", "muse", "Oasis"],
    )
    out = render_new(load_prompts(), profile, ["S"])
    assert "Recent favourites (last 90 days, play count): AllttA (25), Logic (23)\n" in out
    assert "All-time favourites: Logic, Daft Punk\n" in out
    assert "(a hint, not a complete list):\nMuse, Oasis\n" in out
