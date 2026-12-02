import re
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from scout.db import kv_get
from scout.i18n import t
from scout.settings import FIELDS, Settings, save_settings
from scout.web import auth, routes_setup
from scout.web.app import create_app
from web_helpers import PASSWORD, client_for, configure, csrf, login

LB_VALIDATE = "https://api.listenbrainz.org/1/validate-token"
LLM_URL = "http://llm.test/v1"
TEMPLATES = Path(__file__).parents[1] / "src/scout/web/templates"


def setup_form(token, **overrides):
    data = {
        "csrf": token,
        "auth_username": "admin",
        "password": PASSWORD,
        "password_confirm": PASSWORD,
        "listenbrainz_user": "alice",
        "listenbrainz_token": "tok-123",
        "llm_base_url": LLM_URL,
        "llm_model": "m1",
    }
    data.update(overrides)
    return data


@pytest.fixture
def services():
    with respx.mock(assert_all_called=False) as mock:
        mock.get(LB_VALIDATE).respond(json={"valid": True, "user_name": "Alice"})
        mock.get(f"{LLM_URL}/models").respond(json={"data": [{"id": "m1"}, {"id": "m2"}]})
        yield mock


def test_healthz_open(conn):
    r = client_for(conn).get("/healthz")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_unconfigured_redirects_to_setup(conn):
    r = client_for(conn).get("/")
    assert r.status_code == 303 and r.headers["location"] == "/setup"


def test_setup_creates_account_and_settings(conn, services):
    client = client_for(conn)
    token = csrf(client, "/setup")
    r = client.post("/setup", data=setup_form(token))

    assert r.status_code == 303 and r.headers["location"] == "/"
    assert client.get("/settings").text.count(token) == 0  # new CSRF token after rotation
    s = Settings.load(conn, {})
    assert s.is_configured()
    assert s.get("listenbrainz_user") == "alice" and s.get("llm_model") == "m1"
    stored = kv_get(conn, auth.PASSWORD_KEY)
    assert stored and stored != PASSWORD and auth.verify_password(stored, PASSWORD)
    assert client.get("/settings").status_code == 200  # logged in by setup


def test_setup_rejects_token_for_other_user(conn, services):
    services.get(LB_VALIDATE).respond(json={"valid": True, "user_name": "someone"})
    client = client_for(conn)
    r = client.post("/setup", data=setup_form(csrf(client, "/setup")))

    assert r.status_code == 200
    assert t("setup.error.lb_token") in r.text
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0
    assert kv_get(conn, auth.PASSWORD_KEY) is None


def test_setup_rejects_unreachable_llm(conn, services):
    services.get(f"{LLM_URL}/models").mock(side_effect=httpx.ConnectError("down"))
    client = client_for(conn)
    r = client.post("/setup", data=setup_form(csrf(client, "/setup")))

    assert r.status_code == 200 and t("setup.error.llm") in r.text
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0


def test_setup_rejects_bad_password(conn, services):
    client = client_for(conn)
    token = csrf(client, "/setup")
    short = client.post("/setup", data=setup_form(token, password="short", password_confirm="short"))
    mismatch = client.post("/setup", data=setup_form(token, password_confirm="other-password"))

    assert short.status_code == 200 and t("setup.error.password_short", min=8) in short.text
    assert mismatch.status_code == 200 and t("setup.error.password_mismatch") in mismatch.text
    assert kv_get(conn, auth.PASSWORD_KEY) is None


def test_post_without_csrf_rejected(conn, services):
    client = client_for(conn)
    csrf(client, "/setup")  # session exists, but the token is not sent
    r = client.post("/setup", data=setup_form("wrong"))
    assert r.status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0


def test_setup_with_env_password_skips_account(conn, services):
    env = {"AUTH_PASSWORD": PASSWORD}
    client = client_for(conn, env)
    assert client.get("/setup").headers["location"] == "/login"
    login(client)
    page = client.get("/setup")
    assert 'name="password"' not in page.text
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = client.post("/setup", data=setup_form(token, password="", password_confirm=""))
    assert r.status_code == 303 and kv_get(conn, auth.PASSWORD_KEY) is None
    assert Settings.load(conn, env).is_configured()


def test_setup_requires_login_once_password_set(conn):
    configure(conn)
    r = client_for(conn).get("/setup")
    assert r.status_code == 303 and r.headers["location"] == "/login"


def models(client, base_url, token=None):
    token = token or csrf(client, "/setup")
    return client.get("/setup/models", params={"base_url": base_url}, headers={"X-CSRF": token})


def test_setup_models_lists_options(conn, services):
    client = client_for(conn)
    ok = models(client, LLM_URL)
    assert '<option value="m1">' in ok.text and '<option value="m2">' in ok.text
    services.get(f"{LLM_URL}/models").respond(500)
    failed = models(client, LLM_URL)
    assert "disabled" in failed.text and t("setup.error.llm") in failed.text
    assert t("setup.error.llm") in models(client, "http://host:abc/v1").text


def test_setup_models_requires_csrf_header(conn, services):
    client = client_for(conn)
    csrf(client, "/setup")
    assert client.get("/setup/models", params={"base_url": LLM_URL}).status_code == 400
    bad = client.get("/setup/models", params={"base_url": LLM_URL}, headers={"X-CSRF": "wrong"})
    assert bad.status_code == 400
    assert not services.calls


def test_setup_models_sends_stored_key_only_to_stored_url(conn, services):
    other = services.get("http://evil.test/v1/models").respond(json={"data": [{"id": "x"}]})
    client = client_for(conn, {"LLM_API_KEY": "sk-SECRET", "LLM_BASE_URL": LLM_URL + "/"})
    token = csrf(client, "/setup")

    models(client, "http://evil.test/v1", token)
    assert "authorization" not in other.calls.last.request.headers

    assert '<option value="m1">' in models(client, LLM_URL, token).text
    stored = services.routes[1].calls.last.request
    assert stored.headers["authorization"] == "Bearer sk-SECRET"


def test_setup_models_requires_login_once_password_set(conn, services):
    configure(conn)
    r = client_for(conn).get("/setup/models", params={"base_url": LLM_URL})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert not services.calls


def test_setup_rejects_malformed_llm_url(conn, services):
    client = client_for(conn)
    r = client.post("/setup", data=setup_form(csrf(client, "/setup"), llm_base_url="http://host:abc/v1"))
    assert r.status_code == 200 and t("setup.error.llm") in r.text
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0


def test_login_required_after_setup(conn):
    configure(conn)
    client = client_for(conn)
    r = client.get("/settings")
    assert r.status_code == 303 and r.headers["location"] == "/login"

    token = csrf(client, "/login")
    bad = client.post("/login", data={"csrf": token, "username": "admin", "password": "nope-nope"})
    assert bad.status_code == 200 and t("login.error") in bad.text
    good = client.post("/login", data={"csrf": token, "username": "admin", "password": PASSWORD})
    assert good.status_code == 303
    assert client.get("/settings").status_code == 200


def test_logout_clears_session(conn):
    configure(conn)
    client = client_for(conn)
    login(client)
    token = csrf(client, "/settings")
    r = client.post("/logout", data={"csrf": token})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert client.get("/settings").headers["location"] == "/login"


def test_check_login_with_env_password(conn):
    s = Settings.load(conn, {"AUTH_PASSWORD": PASSWORD, "AUTH_USERNAME": "bob"})
    assert auth.password_is_set(conn, s)
    assert auth.check_login(conn, s, "bob", PASSWORD)
    assert not auth.check_login(conn, s, "bob", "wrong")
    assert not auth.check_login(conn, s, "admin", PASSWORD)
    assert not auth.password_is_set(conn, Settings.load(conn, {}))


def test_auth_disabled_skips_login(conn):
    configure(conn, password=None)
    r = client_for(conn, {"AUTH_DISABLED": "true"}).get("/settings")
    assert r.status_code == 200


def test_secrets_never_rendered(conn):
    configure(conn)
    client = client_for(conn)
    login(client)
    page = client.get("/settings")
    assert page.status_code == 200
    assert "tok-123" not in page.text
    assert t("settings.secret_unchanged") in page.text
    assert "tok-123" not in client.get("/setup").text


def test_env_locked_field_disabled(conn):
    configure(conn, password=None)
    client = client_for(conn, {"AUTH_DISABLED": "true", "LLM_MODEL": "x"})
    page = client.get("/settings/llm").text
    assert re.search(r'<input[^>]*id="llm_model"[^>]*disabled', page)
    assert not re.search(r'<input[^>]*id="llm_temperature"[^>]*disabled', page)
    assert t("settings.locked_by_env") in page


def test_settings_save_shows_rejections_and_reschedules(conn, monkeypatch):
    configure(conn, password=None)
    calls = []
    monkeypatch.setattr(routes_setup, "reschedule", lambda sched, s: calls.append(s.get("schedule_time")))
    client = client_for(conn, {"AUTH_DISABLED": "true"}, scheduler=object())
    token = csrf(client, "/settings")

    r = client.post("/settings/maintenance", data={"csrf": token, "retry_count": "abc"})
    assert r.status_code == 200 and t("settings.error.int") in r.text
    r = client.post("/settings/general", data={"csrf": token, "playlist_title": "Mine", "retry_count": "7"})
    assert Settings.load(conn, {}).get("playlist_title") == "Mine"
    assert Settings.load(conn, {}).get("retry_count") == 6  # not a field of this tab: ignored
    assert calls == []

    r = client.post("/settings/general", data={"csrf": token, "schedule_time": "20:30"})
    assert r.status_code == 200 and t("settings.saved") in r.text
    assert calls == ["20:30"]


def test_template_strings_exist_in_locale():
    keys = set()
    for path in TEMPLATES.glob("*.html"):
        keys |= set(re.findall(r'\bt\("([a-z0-9_.]+)"\s*[,)]', path.read_text()))
    assert keys
    keys |= {f"field.{f.key}" for f in FIELDS if not f.env_only}
    keys |= {f"group.{f.group}" for f in FIELDS if not f.env_only}
    keys |= {f"settings.error.{f.kind}" for f in FIELDS}
    assert [k for k in sorted(keys) if t(k) == k] == []


def test_setup_validates_with_injected_http_clients_and_closes_them(conn):
    clients = []

    def handler(request):
        if request.url.path == "/1/validate-token":
            return httpx.Response(200, json={"valid": True, "user_name": "alice"})
        return httpx.Response(200, json={"data": [{"id": "m1"}]})

    def factory():
        clients.append(httpx.Client(transport=httpx.MockTransport(handler)))
        return clients[-1]

    client = TestClient(create_app(conn, None, {}, http_factory=factory), follow_redirects=False)
    r = client.post("/setup", data=setup_form(csrf(client, "/setup")))

    assert r.status_code == 303
    assert len(clients) == 2 and all(c.is_closed for c in clients)


def test_settings_rejects_invalid_schedule_without_rescheduling(conn, monkeypatch):
    configure(conn, password=None)
    calls = []
    monkeypatch.setattr(routes_setup, "reschedule", lambda sched, s: calls.append(s))
    client = client_for(conn, {"AUTH_DISABLED": "true"}, scheduler=object())
    token = csrf(client, "/settings")
    r = client.post(
        "/settings",
        data={"csrf": token, "schedule_day": "funday", "schedule_time": "25:00", "timezone": "Mars/X"},
    )
    assert r.status_code == 200
    for kind in ("day", "time", "tz"):
        assert t(f"settings.error.{kind}") in r.text
    s = Settings.load(conn, {})
    assert (s.get("schedule_day"), s.get("schedule_time"), s.get("timezone")) == (
        "sun", "21:00", "Europe/Paris",
    )
    assert calls == []


def test_settings_server_change_clears_stored_llm_key(conn):
    configure(conn, password=None)
    save_settings(conn, Settings.load(conn, {}), {"llm_api_key": "sk-old"})
    client = client_for(conn, {"AUTH_DISABLED": "true"})
    token = csrf(client, "/settings")
    r = client.post("/settings", data={"csrf": token, "llm_base_url": "http://other.test/v1", "llm_api_key": ""})
    assert r.status_code == 200
    s = Settings.load(conn, {})
    assert s.get("llm_base_url") == "http://other.test/v1" and s.get("llm_api_key") is None


def test_setup_server_change_never_sends_and_clears_stored_llm_key(conn, services):
    save_settings(conn, Settings.load(conn, {}), {"llm_base_url": LLM_URL, "llm_api_key": "sk-old"})
    other = services.get("http://other.test/v1/models").respond(json={"data": [{"id": "m1"}]})
    client = client_for(conn)
    form = setup_form(csrf(client, "/setup"), llm_base_url="http://other.test/v1", llm_api_key="")
    r = client.post("/setup", data=form)
    assert r.status_code == 303
    assert "authorization" not in other.calls.last.request.headers
    assert Settings.load(conn, {}).get("llm_api_key") is None


def test_every_setting_is_in_exactly_one_tab():
    from scout.settings import FIELDS

    placed = [k for tab in routes_setup.SETTINGS_TABS for k in routes_setup._tab_keys(tab)]
    assert sorted(placed) == sorted(f.key for f in FIELDS if not f.env_only)


def test_tabs_render_and_unknown_tab_is_404(conn):
    configure(conn, password=None)
    client = client_for(conn, {"AUTH_DISABLED": "true"})
    for tab in routes_setup.SETTINGS_TABS:
        page = client.get(f"/settings/{tab}")
        assert page.status_code == 200 and f'action="/settings/{tab}"' in page.text
    assert client.get("/settings/nope").status_code == 404
    general = client.get("/settings").text
    assert '<select id="schedule_day"' in general and t("weekday.6") in general


def test_notification_test_button_reports_each_destination(conn, monkeypatch):
    from scout import notify

    configure(conn, password=None)
    sent = []
    monkeypatch.setattr(notify, "_webhook", lambda url, n: sent.append(("webhook", n.event)) or True)
    monkeypatch.setattr(notify, "_services", lambda url, n: sent.append((url, n.event)) or url.startswith("ntfy"))
    client = client_for(conn, {"AUTH_DISABLED": "true", "WEBHOOK_URL": "https://hooks.example/secret-x",
                               "NOTIFY_URLS": "ntfy://t discord://id/secret-tok"})
    page = client.get("/settings/notifications").text
    assert 'action="/notifications/test"' in page
    token = csrf(client, "/settings/notifications")

    r = client.post("/notifications/test", data={"csrf": token})

    assert r.status_code == 303 and r.headers["location"] == "/settings/notifications"
    assert sent == [("webhook", "test"), ("ntfy://t", "test"), ("discord://id/secret-tok", "test")]
    page = client.get("/settings/notifications").text
    assert t("notify.test_sent", to="webhook (hooks.example), ntfy") in page
    assert t("notify.test_failed", to="discord") in page
    assert "secret" not in page


def test_notification_test_without_destination_says_so(conn):
    configure(conn, password=None)
    client = client_for(conn, {"AUTH_DISABLED": "true"})
    token = csrf(client, "/settings/notifications")
    client.post("/notifications/test", data={"csrf": token})
    assert t("notify.test_none") in client.get("/settings/notifications").text


def test_notification_urls_are_visible_while_typing_but_never_shown_back(conn):
    configure(conn, password=None)
    save_settings(conn, Settings.load(conn, {}), {"webhook_url": "https://h/secret-path"})
    client = client_for(conn, {"AUTH_DISABLED": "true"})
    page = client.get("/settings/notifications").text
    assert re.search(r'<input id="webhook_url"[^>]*type="text"', page)
    assert re.search(r'<input id="notify_urls"[^>]*type="text"', page)
    assert "secret-path" not in page
    assert re.search(r'<input id="webhook_url"[^>]*value="https://h/•••"', page)
    assert t("notify.intro") in page and t("help.webhook_url") in page
    assert re.search(r'<input id="listenbrainz_token"[^>]*type="password"', client.get("/settings/general").text)


def test_masked_notification_urls_round_trip(conn):
    configure(conn, password=None)
    save_settings(conn, Settings.load(conn, {}), {"webhook_url": "https://h/key-1", "notify_urls": "ntfy://topic"})
    client = client_for(conn, {"AUTH_DISABLED": "true"})
    token = csrf(client, "/settings/notifications")

    client.post("/settings/notifications", data={"csrf": token, "webhook_url": "https://h/•••", "notify_urls": "ntfy://•••"})
    s = Settings.load(conn, {})
    assert (s.get("webhook_url"), s.get("notify_urls")) == ("https://h/key-1", "ntfy://topic")

    r = client.post("/settings/notifications", data={"csrf": token, "webhook_url": "https://h/•••x", "notify_urls": ""})
    assert t("settings.error.masked") in r.text
    s = Settings.load(conn, {})
    assert s.get("webhook_url") == "https://h/key-1" and not s.has("notify_urls")

    client.post("/settings/notifications", data={"csrf": token, "webhook_url": "https://new/k2"})
    assert Settings.load(conn, {}).get("webhook_url") == "https://new/k2"
