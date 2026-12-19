from scout.normalize import norm_name, norm_title


def test_accents_and_case():
    assert norm_name("Sigur Rós") == norm_name("sigur ros") == "sigur ros"


def test_leading_the_and_ampersand():
    assert norm_name("The Beatles") == "beatles"
    assert norm_name("Simon & Garfunkel") == "simon and garfunkel"


def test_featuring_dropped():
    assert norm_name("Daft Punk feat. Pharrell Williams") == "daft punk"
    assert norm_name("Eminem ft. Rihanna") == "eminem"


def test_title_suffixes_dropped():
    assert norm_title("Karma Police (Remastered)") == "karma police"
    assert norm_title("Black Hole Sun - 2016 Remaster") == "black hole sun"
    assert norm_title("Creep [Live]") == "creep"


def test_title_keeps_meaningful_words():
    assert norm_title("Live Forever") == "live forever"
    assert norm_title("Don't Stop Me Now") == "dont stop me now"


def test_cjk_names_kept():
    assert norm_name("宇多田ヒカル") == "宇多田ヒカル"
    assert norm_name("宇多田ヒカル") != norm_name("椎名林檎")


def test_cyrillic_names_kept():
    assert norm_name("Кино") == "кино"
    assert norm_name("Кино-Фильм") == "кино фильм"
    assert norm_name("Кино") != norm_name("Кино-Фильм")


def test_korean_names_kept():
    assert norm_name("아이유") != ""
    assert norm_name("아이유") == norm_name(" 아이유 ")
    assert norm_name("아이유") != norm_name("방탄소년단")


def test_non_latin_titles_kept():
    assert norm_title("Звезда по имени Солнце") == "звезда по имени солнце"
    assert norm_title("First Love (Remastered)") == "first love"


def test_punctuation_only_falls_back_to_raw():
    assert norm_name("!!!") == "!!!"
    assert norm_title("?!") == "?!"
    assert norm_name("") == ""


def test_title_suffix_needs_whole_word():
    assert norm_title("Song - Edith") == "song edith"
    assert norm_title("Song - Mixtape") == "song mixtape"
    assert norm_title("Song - Radio Edit") == "song"


def test_title_suffix_after_en_and_em_dash():
    assert norm_title("Title – 2011 Remaster") == "title"
    assert norm_title("Title — Live at Wembley") == "title"


def test_same_title_accepts_a_bracketed_part_written_without_brackets():
    from scout.normalize import same_title

    assert same_title("21st Century (Digital Boy)", "21st Century Digital Boy")
    assert same_title("Grey (Original Mix)", "Grey")
    assert same_title("Trop beau", "Trop Beau")
    assert same_title("What’s up, people?!", "What's Up, People⁈")
    assert not same_title("21st Century (Digital Boy)", "Digital Boy")
    assert not same_title("", "")


def test_is_variant_spots_remixes_and_live_versions_but_not_the_original():
    from scout.normalize import is_variant

    for title in ("Fair Chance (Floating Points remix)", "Acid Rain (Skeler Remix)", "Song - Live at Wembley",
                  "Song [Acoustic]", "Song (Instrumental)", "Song (sped up)", "Song (Demo)", "Song - RMX"):
        assert is_variant(title), title
    for title in ("Grey (Original Mix)", "21st Century (Digital Boy)", "Remix Your Life", "Live Forever",
                  "Song (Radio Edit)", "Song - 2011 Remaster"):
        assert not is_variant(title), title


def test_words_fold_letters_and_symbols():
    from scout.normalize import fold_text, words
    assert words("Røyksopp & Ke$ha") == {"royksopp", "and", "kesha"}
    assert fold_text("A$AP Rocky - Praise (feat. X)") == "asap rocky praise feat x"


def test_is_variant_can_ignore_the_title_itself():
    from scout.normalize import is_variant
    assert is_variant("01 - Live Forever")
    assert not is_variant("01 - Live Forever", title_words={"live", "forever"})
    assert is_variant("Live Forever (Live)", title_words={"live", "forever"})


def test_version_tails_and_underscores():
    from scout.normalize import is_variant, version_tails
    assert version_tails("Intro (Fred Falke remix)") == [{"fred", "falke", "remix"}]
    assert version_tails("Song (Remastered) - Live") == [{"live"}]
    assert is_variant("intro_(fred_falke_remix)")
