from music_recommander.settings import FIELD_BY_KEY, Settings, save_settings


def test_default_db_env_precedence(conn):
    s = Settings.load(conn, {})
    assert s.get("llm_temperature") == 0.5 and s.source("llm_temperature") == "default"
    save_settings(conn, s, {"llm_temperature": "0.7"})
    s = Settings.load(conn, {})
    assert s.get("llm_temperature") == 0.7 and s.source("llm_temperature") == "db"
    s = Settings.load(conn, {"LLM_TEMPERATURE": "0.2"})
    assert s.get("llm_temperature") == 0.2 and s.is_locked("llm_temperature")
    assert s.source("llm_temperature") == "env"


def test_locked_and_env_only_not_saved(conn):
    s = Settings.load(conn, {"LLM_MODEL": "a"})
    save_settings(conn, s, {"llm_model": "b", "auth_password": "x", "bogus": "y"})
    assert Settings.load(conn, {}).get("llm_model") is None
    assert Settings.load(conn, {}).get("auth_password") is None
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0


def test_env_only_read_from_env(conn):
    s = Settings.load(conn, {"AUTH_PASSWORD": "pw"})
    assert s.get("auth_password") == "pw" and s.is_locked("auth_password")


def test_blank_secret_keeps_value(conn):
    save_settings(conn, Settings.load(conn, {}), {"listenbrainz_token": "tok"})
    save_settings(conn, Settings.load(conn, {}), {"listenbrainz_token": ""})
    assert Settings.load(conn, {}).get("listenbrainz_token") == "tok"


def test_blank_non_secret_resets_to_default(conn):
    save_settings(conn, Settings.load(conn, {}), {"playlist_title": "Mine"})
    s = Settings.load(conn, {})
    assert s.get("playlist_title") == "Mine"
    save_settings(conn, s, {"playlist_title": "  "})
    s = Settings.load(conn, {})
    assert s.get("playlist_title") == "Weekly Discovery" and s.source("playlist_title") == "default"


def test_empty_env_counts_as_unset(conn):
    s = Settings.load(conn, {"LLM_MODEL": ""})
    assert not s.is_locked("llm_model") and s.get("llm_model") is None


def test_is_configured(conn):
    env = {"LISTENBRAINZ_USER": "u", "LISTENBRAINZ_TOKEN": "t", "LLM_MODEL": "m"}
    assert Settings.load(conn, env).is_configured()
    assert not Settings.load(conn, {}).is_configured()


def test_has_and_library_configured(conn):
    s = Settings.load(conn, {})
    assert s.has("llm_base_url") and not s.has("llm_model")
    assert not s.library_configured()
    env = {"JELLYFIN_URL": "http://j", "JELLYFIN_API_KEY": "k", "JELLYFIN_USER": "u"}
    assert Settings.load(conn, env).library_configured()


def test_bool_parsing(conn):
    assert Settings.load(conn, {"AUTH_DISABLED": "TRUE"}).get("auth_disabled") is True
    assert Settings.load(conn, {"AUTH_DISABLED": "no"}).get("auth_disabled") is False
    assert Settings.load(conn, {}).get("auth_disabled") is False


def test_int_and_registry(conn):
    assert Settings.load(conn, {}).get("retry_count") == 6
    assert FIELD_BY_KEY["notify_urls"].secret and FIELD_BY_KEY["auth_password"].env_only
