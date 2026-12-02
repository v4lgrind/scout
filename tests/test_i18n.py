import json
from importlib.resources import files

from scout.i18n import pick_language, set_language, t
from web_helpers import client_for, configure


def load(lang):
    return json.loads(files("scout").joinpath(f"locales/{lang}.json").read_text(encoding="utf-8"))


def test_french_has_exactly_the_english_keys_and_placeholders():
    import re

    en, fr = load("en"), load("fr")
    assert set(en) == set(fr)
    for key in en:
        assert set(re.findall(r"{(\w+)}", en[key])) == set(re.findall(r"{(\w+)}", fr[key])), key


def test_pick_language():
    assert pick_language("fr", "en-US") == "fr"
    assert pick_language("auto", "fr-FR,fr;q=0.9,en;q=0.8") == "fr"
    assert pick_language("auto", "de-DE,en;q=0.5") == "en"
    assert pick_language("auto", "de-DE") == "en"
    assert pick_language("auto", None) == "en"


def test_t_uses_the_current_language():
    set_language("fr")
    try:
        assert t("nav.settings") == "Réglages"
    finally:
        set_language("en")
    assert t("nav.settings") == "Settings"


def test_pages_follow_the_browser_language_unless_forced(conn):
    configure(conn, password=None)
    client = client_for(conn, {"AUTH_DISABLED": "true"})
    page = client.get("/", headers={"Accept-Language": "fr-FR,fr;q=0.9"}).text
    assert "Réglages" in page and '<html lang="fr">' in page
    assert "Settings" in client.get("/", headers={"Accept-Language": "en"}).text
    forced = client_for(conn, {"AUTH_DISABLED": "true", "UI_LANGUAGE": "en"})
    assert "Settings" in forced.get("/", headers={"Accept-Language": "fr"}).text
