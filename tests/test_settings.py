from scout.settings import FIELD_BY_KEY, Settings, save_settings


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


def test_invalid_save_rejected_others_saved(conn):
    s = Settings.load(conn, {})
    errors = save_settings(
        conn, s,
        {"retry_count": "abc", "llm_temperature": "hot", "auth_disabled": "maybe",
         "playlist_title": "Ok"},
    )
    assert errors == {
        "retry_count": "must be an integer",
        "llm_temperature": "must be a number",
        "auth_disabled": "must be true or false",
    }
    s = Settings.load(conn, {})
    assert s.get("retry_count") == 6 and s.get("playlist_title") == "Ok"
    assert save_settings(conn, s, {"auth_disabled": "Off", "retry_count": "3"}) == {}


def test_invalid_env_falls_back_to_default(conn, caplog):
    s = Settings.load(conn, {"RETRY_COUNT": "six", "AUTH_DISABLED": "maybe"})
    assert s.get("retry_count") == 6 and s.get("auth_disabled") is False
    assert "retry_count" in caplog.text and "six" not in caplog.text


def test_whitespace_env_not_locked(conn):
    s = Settings.load(conn, {"LLM_MODEL": "  "})
    assert not s.is_locked("llm_model") and s.get("llm_model") is None
    assert Settings.load(conn, {"LLM_MODEL": " m "}).get("llm_model") == "m"


SCHEDULE_BAD = {
    "schedule_day": "funday",
    "schedule_time": "25:00",
    "timezone": "Mars/Olympus_Mons",
    "explo_fetch_day": "",
    "explo_fetch_time": "4h",
}


def test_schedule_values_validated_on_save(conn):
    bad = {**SCHEDULE_BAD, "explo_fetch_day": "someday"}
    errors = save_settings(conn, Settings.load(conn, {}), bad)
    assert set(errors) == set(bad)
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0
    for value in ("24:00", "12:60", "1:30", "12-30", "ab:cd"):
        assert "schedule_time" in save_settings(conn, Settings.load(conn, {}), {"schedule_time": value})
    assert "timezone" in save_settings(conn, Settings.load(conn, {}), {"timezone": "../etc/passwd"})


def test_valid_schedule_values_saved(conn):
    good = {
        "schedule_day": "Fri",
        "schedule_time": "08:30",
        "timezone": "America/New_York",
        "explo_fetch_day": "tue",
        "explo_fetch_time": "23:59",
    }
    assert save_settings(conn, Settings.load(conn, {}), good) == {}
    s = Settings.load(conn, {})
    assert s.get("schedule_day") == "fri"
    assert s.get("schedule_time") == "08:30"
    assert s.get("timezone") == "America/New_York"
    assert s.get("explo_fetch_day") == "tue"
    assert s.get("explo_fetch_time") == "23:59"


def test_invalid_env_schedule_values_fall_back_to_default(conn, caplog):
    env = {"SCHEDULE_DAY": "funday", "SCHEDULE_TIME": "9", "TZ": ":/etc/localtime"}
    s = Settings.load(conn, env)
    assert s.get("schedule_day") == "sun"
    assert s.get("schedule_time") == "21:00"
    assert s.get("timezone") == "Europe/Paris"
    assert "timezone" in caplog.text


def test_invalid_stored_schedule_values_fall_back_to_default(conn):
    conn.executemany(
        "INSERT INTO settings (key, value) VALUES (?, ?)",
        [(k, v) for k, v in SCHEDULE_BAD.items()],
    )
    s = Settings.load(conn, {})
    assert [s.get(k) for k in SCHEDULE_BAD] == ["sun", "21:00", "Europe/Paris", "mon", "04:00"]


def _store_llm(conn, url="http://a.test/v1", key="sk-old"):
    save_settings(conn, Settings.load(conn, {}), {"llm_base_url": url, "llm_api_key": key})


def test_llm_key_cleared_when_server_changes_without_new_key(conn):
    _store_llm(conn)
    save_settings(conn, Settings.load(conn, {}), {"llm_base_url": "http://b.test/v1", "llm_api_key": ""})
    s = Settings.load(conn, {})
    assert s.get("llm_base_url") == "http://b.test/v1" and s.get("llm_api_key") is None


def test_llm_key_cleared_when_server_reset_to_default(conn):
    _store_llm(conn)
    save_settings(conn, Settings.load(conn, {}), {"llm_base_url": ""})
    assert Settings.load(conn, {}).get("llm_api_key") is None


def test_llm_key_kept_for_same_server(conn):
    _store_llm(conn)
    save_settings(conn, Settings.load(conn, {}), {"llm_base_url": "http://a.test/v1/", "llm_api_key": ""})
    save_settings(conn, Settings.load(conn, {}), {"llm_model": "m"})
    assert Settings.load(conn, {}).get("llm_api_key") == "sk-old"


def test_llm_key_replaced_when_server_changes_with_new_key(conn):
    _store_llm(conn)
    save_settings(conn, Settings.load(conn, {}), {"llm_base_url": "http://b.test/v1", "llm_api_key": "sk-new"})
    assert Settings.load(conn, {}).get("llm_api_key") == "sk-new"


def test_env_llm_key_untouched_by_server_change(conn):
    s = Settings.load(conn, {"LLM_API_KEY": "sk-env"})
    save_settings(conn, s, {"llm_base_url": "http://b.test/v1"})
    assert Settings.load(conn, {"LLM_API_KEY": "sk-env"}).get("llm_api_key") == "sk-env"


def test_prefetch_time_validated_and_defaulted(conn):
    for value in ("24:00", "3:30", "abc"):
        assert "prefetch_time" in save_settings(conn, Settings.load(conn, {}), {"prefetch_time": value})
    assert Settings.load(conn, {}).get("prefetch_time") == "03:30"
    assert save_settings(conn, Settings.load(conn, {}), {"prefetch_time": "02:15"}) == {}
    assert Settings.load(conn, {}).get("prefetch_time") == "02:15"


def test_invalid_env_prefetch_time_falls_back(conn):
    assert Settings.load(conn, {"PREFETCH_TIME": "99:99"}).get("prefetch_time") == "03:30"


def test_choice_setting_accepts_only_its_values(conn):
    errors = save_settings(conn, Settings.load(conn, {}), {"housekeeping_mode": "maybe"})
    assert "housekeeping_mode" in errors
    assert Settings.load(conn, {}).get("housekeeping_mode") == "off"

    assert save_settings(conn, Settings.load(conn, {}), {"housekeeping_mode": "DRY_RUN"}) == {}
    assert Settings.load(conn, {}).get("housekeeping_mode") == "dry_run"


def test_extra_body_setting_must_be_a_json_object(conn):
    for bad in ("not json", "[1, 2]", "3"):
        assert "llm_extra_body" in save_settings(conn, Settings.load(conn, {}), {"llm_extra_body": bad})
    good = '{"chat_template_kwargs": {"enable_thinking": false}}'
    assert save_settings(conn, Settings.load(conn, {}), {"llm_extra_body": good}) == {}
    assert Settings.load(conn, {}).get("llm_extra_body") == good


def test_quotas_are_bounded(conn):
    errors = save_settings(conn, Settings.load(conn, {}), {"new_tracks": "101", "known_tracks": "-1"})
    assert set(errors) == {"new_tracks", "known_tracks"}
    assert save_settings(conn, Settings.load(conn, {}), {"new_tracks": "20", "known_tracks": "5"}) == {}
    s = Settings.load(conn, {})
    assert (s.get("new_tracks"), s.get("known_tracks")) == (20, 5)
