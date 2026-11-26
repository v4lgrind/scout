from music_recommander.normalize import norm_name, norm_title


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
