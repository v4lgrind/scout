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
