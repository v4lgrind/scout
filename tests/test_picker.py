from scout.picker import candidates, search_text
from scout.slskd import SlskdFile


def f(path, user="u", ext=None, length=320, bit_rate=None, locked=False, free=True, queue=0, speed=1000):
    ext = ext or path.rsplit(".", 1)[-1]
    return SlskdFile(user, path, 1000, ext, bit_rate, length, locked, free, queue, speed)


def pick(artist, title, *files, duration=320):
    return candidates(list(files), artist, title, duration)


def test_flac_matching_title_artist_and_duration_is_kept():
    good = f("@@x\\Music\\Daft Punk\\Discovery\\01 - One More Time.flac", length=321)
    assert pick("Daft Punk", "One More Time", good) == [good]


def test_wrong_song_remix_extended_mix_or_far_duration_are_dropped():
    assert pick("Daft Punk", "One More Time",
                f("@@x\\Daft Punk\\One More Time (Club Remix).flac"),
                f("@@x\\Daft Punk\\One More Time (Extended Mix).flac"),
                f("@@x\\Daft Punk\\Aerodynamic.flac"),
                f("@@x\\Daft Punk\\One More Time.flac", length=600)) == []


def test_unknown_duration_does_not_drop_the_file():
    file = f("@@x\\Daft Punk\\One More Time.flac", length=None)
    assert pick("Daft Punk", "One More Time", file) == [file]
    assert pick("Daft Punk", "One More Time", f("@@x\\Daft Punk\\One More Time.flac"), duration=None)


def test_locked_files_low_bitrate_mp3_and_other_formats_are_dropped():
    assert pick("Daft Punk", "One More Time",
                f("@@x\\Daft Punk\\One More Time.flac", locked=True),
                f("@@x\\Daft Punk\\One More Time.mp3", bit_rate=128),
                f("@@x\\Daft Punk\\One More Time.mp3", bit_rate=None),
                f("@@x\\Daft Punk\\One More Time.ogg")) == []


def test_flac_first_then_free_slot_short_queue_fast_peer():
    mp3 = f("@@m\\Daft Punk\\One More Time.mp3", user="m", bit_rate=320)
    busy = f("@@b\\Daft Punk\\One More Time.flac", user="b", free=False, queue=50)
    slow = f("@@s\\Daft Punk\\One More Time.flac", user="s", speed=10)
    fast = f("@@f\\Daft Punk\\One More Time.flac", user="f", speed=9000)
    assert pick("Daft Punk", "One More Time", mp3, busy, slow, fast) == [fast, slow, busy]


def test_one_file_per_peer_and_at_most_three():
    same_peer = [f(f"@@a\\Daft Punk\\{n}\\One More Time.flac", user="a") for n in range(3)]
    others = [f(f"@@{u}\\Daft Punk\\One More Time.flac", user=u) for u in "bcd"]
    chosen = pick("Daft Punk", "One More Time", *same_peer, *others)
    assert len(chosen) == 3
    assert len({c.username for c in chosen}) == 3


def test_only_the_main_artist_is_required():
    assert pick("Calvin Harris & Dua Lipa", "One Kiss", f("@@x\\Calvin Harris\\One Kiss.flac"))
    assert pick("Daft Punk feat. Romanthony", "One More Time", f("@@x\\Daft Punk\\One More Time.flac"))
    assert pick("Rihanna", "Work feat. Drake", f("@@x\\Rihanna\\Work.flac"))


def test_tricky_names():
    assert pick("Live", "Lightning Crashes", f("@@x\\Live\\Live - Lightning Crashes.flac"))
    assert pick("Oasis", "Live Forever", f("@@x\\Oasis\\Live Forever.flac"))
    assert pick("Röyksopp", "Eple", f("@@x\\Royksopp\\Eple.flac"))
    assert pick("The Beatles", "Help!", f("@@x\\Beatles\\Help.flac"))


def test_a_requested_variant_needs_the_same_variant():
    remix = f("@@x\\Alan Braxe\\Intro (Fred Falke Remix).flac")
    original = f("@@y\\Alan Braxe\\01 - Intro.flac", user="y")
    other_remix = f("@@z\\Alan Braxe\\Intro (Breakbot Remix).flac", user="z")
    assert pick("Alan Braxe & Fred Falke", "Intro (Fred Falke remix)", remix, original, other_remix) == [remix]
    assert search_text("Alan Braxe & Fred Falke", "Intro (Fred Falke remix)") == "alan braxe intro fred falke remix"


def test_search_text_is_main_artist_and_core_title():
    assert search_text("Calvin Harris & Dua Lipa", "One Kiss (Remastered)") == "calvin harris one kiss"
    assert search_text("Rihanna", "Work feat. Drake") == "rihanna work"


def test_variant_title_with_guest_still_needs_the_same_variant():
    title = "Song (feat. Drake) [Kaytranada Remix]"
    assert pick("X", title, f("@@a\\X\\Song.flac")) == []
    assert pick("X", title, f("@@a\\X\\Song (Other Remix).flac")) == []
    right = f("@@a\\X\\Song (feat. Drake) [Kaytranada Remix].flac")
    assert pick("X", title, right) == [right]


def test_dollar_in_names_matches_folded_paths():
    assert pick("A$AP Rocky", "Praise the Lord", f("@@a\\ASAP Rocky\\Praise the Lord.flac"))
    assert search_text("A$AP Rocky", "Praise the Lord") == "asap rocky praise the lord"


def test_title_after_a_dash_is_not_taken_for_a_version():
    assert pick("Oasis", "Live Forever", f("@@a\\Oasis\\01 - Live Forever.flac"))
    assert pick("Oasis", "Live Forever", f("@@a\\Oasis - Live Forever.flac"))
    assert pick("Goo Goo Dolls", "Acoustic #3", f("@@a\\Goo Goo Dolls\\05 - Acoustic #3.flac"))
    assert pick("Oasis", "Live Forever", f("@@a\\Oasis\\Live Forever (Live).flac")) == []


def test_names_made_of_punctuation_do_not_match_everything():
    assert pick("!!!", "?", f("@@a\\Anyone\\Anything.flac")) == []


def test_live_album_folder_is_dropped_when_duration_is_unknown():
    live = f("@@a\\Oasis\\Familiar to Millions (Live)\\01 - Wonderwall.flac", length=None)
    assert pick("Oasis", "Wonderwall", live) == []


def test_mp3_at_the_bitrate_threshold_is_kept_below_dropped():
    ok = f("@@a\\Blur\\Song 2.mp3", bit_rate=256)
    assert pick("Blur", "Song 2", ok, f("@@b\\Blur\\Song 2.mp3", user="b", bit_rate=255)) == [ok]


def test_duration_gap_of_ten_seconds_is_kept_eleven_dropped():
    assert pick("Blur", "Song 2", f("@@a\\Blur\\Song 2.flac", length=330))
    assert pick("Blur", "Song 2", f("@@a\\Blur\\Song 2.flac", length=331)) == []


def test_shorter_queue_first_when_slots_are_equal():
    long_q = f("@@l\\Blur\\Song 2.flac", user="l", queue=9)
    short_q = f("@@s\\Blur\\Song 2.flac", user="s", queue=1)
    assert pick("Blur", "Song 2", long_q, short_q) == [short_q, long_q]


def test_the_best_file_of_a_peer_is_the_one_kept():
    mp3 = f("@@a\\Blur\\Song 2.mp3", bit_rate=320)
    flac = f("@@a\\Blur\\Song 2.flac")
    assert pick("Blur", "Song 2", mp3, flac) == [flac]


def test_untitled_keeps_its_brackets():
    assert pick("Sigur Rós", "(Untitled)", f("@@a\\Sigur Ros\\Untitled.flac"))
    assert pick("Sigur Rós", "(Untitled)", f("@@a\\Sigur Ros\\Svefn-g-englar.flac")) == []


def test_another_remix_featuring_the_same_artists_is_dropped():
    title = "Intro (Fred Falke remix)"
    other = f("@@a\\C_Club\\Alan Braxe, Fred Falke - Intro (Jerome Robins 'Trocadero' Remix).flac")
    underscored = f("@@b\\Alan_Braxe\\02-alan_braxe_and_fred_falke-intro_(fred_falke_remix)-d11dff.flac", user="b")
    assert pick("Alan Braxe & Fred Falke", title, other, underscored) == [underscored]
