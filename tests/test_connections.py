"""The "Test connection" buttons: each service is checked with the values typed in the form."""

import re
from html import unescape

import httpx
import pytest
import respx

from scout.i18n import t
from scout.settings import Settings, save_settings
from web_helpers import client_for, configure, csrf, login

LLM = "http://llm.test/v1"
JF = "http://jf.test:8096"
SLSKD = "http://slskd.test:5030"
LB_VALIDATE = "https://api.listenbrainz.org/1/validate-token"


@pytest.fixture
def web():
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def press(client, service, token=None, **fields):
    data = {"csrf": token or csrf(client, "/setup"), **fields}
    return client.post(f"/setup/test/{service}", data=data)


def llm(client, **fields):
    return press(client, "llm", **{"llm_base_url": LLM, "llm_api_key": "", "llm_model": "", **fields})


def needs_key(key):
    """A server that lists its models only with the right key."""
    def reply(request):
        if request.headers.get("authorization") != f"Bearer {key}":
            return httpx.Response(401, json={"detail": "Not authenticated"})
        return httpx.Response(200, json={"data": [{"id": "m1"}, {"id": "m<2"}]})
    return reply


# --- LLM -------------------------------------------------------------------


def test_llm_uses_the_key_just_typed_and_suggests_the_models(conn, web):
    web.get(f"{LLM}/models").mock(side_effect=needs_key("sk-new"))
    r = llm(client_for(conn), llm_api_key="sk-new")
    assert r.status_code == 200 and "✔" in r.text
    assert t("connection.llm_ok", count=2) in r.text
    assert 'id="llm-models"' in r.text and '<option value="m1">' in r.text and "m&lt;2" in r.text


def test_llm_wrong_or_missing_key(conn, web):
    web.get(f"{LLM}/models").mock(side_effect=needs_key("sk-new"))
    client = client_for(conn)
    wrong = llm(client, llm_api_key="sk-bad")
    assert "✖" in wrong.text and t("connection.bad_key") in wrong.text
    assert t("connection.key_needed") in llm(client).text


def test_llm_address_that_is_a_web_page(conn, web):
    web.get(f"{LLM}/models").respond(200, html="<!doctype html><title>Open WebUI</title>")
    assert t("connection.not_llm") in llm(client_for(conn)).text


@pytest.mark.parametrize("url", ["http://host:abc/v1", "llm.test/v1"])
def test_llm_malformed_address(conn, url):  # refused by httpx itself, nothing is sent
    assert t("connection.unreachable") in llm(client_for(conn), llm_base_url=url).text


def test_llm_server_down_or_failing(conn, web):
    client = client_for(conn)
    web.get(f"{LLM}/models").mock(side_effect=httpx.ConnectError("down"))
    assert t("connection.unreachable") in llm(client).text
    web.get(f"{LLM}/models").respond(503)
    assert t("connection.http_error", status=503) in llm(client).text


@pytest.mark.parametrize(("status", "ok", "message"), [
    (401, False, "connection.bad_key"),
    (200, True, None),
    (404, True, "connection.key_unchecked"),
])
def test_llm_public_model_list_does_not_vouch_for_the_key(conn, web, status, ok, message):
    # OpenRouter lists its models to anyone, even with a wrong key.
    web.get(f"{LLM}/models").respond(json={"data": [{"id": "m1"}]})
    key = web.get(f"{LLM}/key").respond(status, json={})
    r = llm(client_for(conn), llm_api_key="sk-x")
    assert key.calls.last.request.headers["authorization"] == "Bearer sk-x"
    assert ("✔" in r.text) is ok
    assert (t("connection.key_unchecked") in r.text) is (message == "connection.key_unchecked")
    assert (t("connection.bad_key") in r.text) is (message == "connection.bad_key")


def test_llm_model_the_server_does_not_list(conn, web):
    web.get(f"{LLM}/models").respond(json={"data": [{"id": "m1"}]})
    client = client_for(conn)
    assert t("connection.model_unknown", model="typo") in unescape(llm(client, llm_model="typo").text)
    assert t("connection.model_unknown", model="m1") not in unescape(llm(client, llm_model="m1").text)


# --- the other services ----------------------------------------------------


def test_listenbrainz(conn, web):
    client = client_for(conn)
    fields = {"listenbrainz_user": "alice", "listenbrainz_token": "tok"}
    route = web.get(LB_VALIDATE).respond(json={"valid": True, "user_name": "Alice"})
    assert "✔" in press(client, "listenbrainz", **fields).text
    assert route.calls.last.request.headers["authorization"] == "Token tok"
    web.get(LB_VALIDATE).respond(json={"valid": True, "user_name": "bob"})
    assert t("connection.lb_other_user") in press(client, "listenbrainz", **fields).text
    web.get(LB_VALIDATE).respond(json={"valid": False})
    assert t("connection.bad_key") in press(client, "listenbrainz", **fields).text


def test_jellyfin(conn, web):
    client = client_for(conn)
    fields = {"jellyfin_url": JF, "jellyfin_api_key": "k", "jellyfin_user": "alice"}
    route = web.get(f"{JF}/Users").respond(json=[{"Name": "Alice", "Id": "u1"}, {"Name": "carol", "Id": "u2"}])
    assert "✔" in press(client, "jellyfin", **fields).text
    assert 'Token="k"' in route.calls.last.request.headers["authorization"]
    unknown = press(client, "jellyfin", **{**fields, "jellyfin_user": "bob"})
    assert t("connection.jellyfin_user") in unknown.text and "carol" not in unknown.text
    web.get(f"{JF}/Users").respond(401)
    assert t("connection.bad_key") in press(client, "jellyfin", **fields).text
    web.get(f"{JF}/Users").mock(side_effect=httpx.ConnectError("down"))
    assert t("connection.unreachable") in press(client, "jellyfin", **fields).text
    web.get(f"{JF}/Users").respond(200, html="<html>")
    assert t("connection.not_jellyfin") in press(client, "jellyfin", **fields).text


def test_slskd(conn, web):
    client = client_for(conn)
    fields = {"slskd_url": SLSKD, "slskd_api_key": "k"}
    web.get(f"{SLSKD}/api/v0/searches").respond(json=[])
    web.get(f"{SLSKD}/api/v0/application").respond(json={"version": {"current": "0.26.2.0"}})
    web.put(url__startswith=f"{SLSKD}/api/v0/searches/").respond(404)
    assert "✔" in press(client, "slskd", **fields).text
    web.get(f"{SLSKD}/api/v0/searches").respond(401)
    assert t("downloads.check.bad_key") in press(client, "slskd", **fields).text


@pytest.mark.parametrize("service", ["listenbrainz", "jellyfin", "slskd"])  # the LLM address has a default
def test_empty_fields_are_named_and_nothing_is_called(conn, web, service):
    r = press(client_for(conn), service)
    assert "✖" in r.text and t("connection.missing", fields="").strip(" .") in r.text
    assert not web.calls


@pytest.mark.parametrize(("service", "fields"), [
    ("llm", {"llm_base_url": LLM, "llm_api_key": "sk-••••"}),
    ("jellyfin", {"jellyfin_url": JF, "jellyfin_api_key": "••••", "jellyfin_user": "a"}),
    ("listenbrainz", {"listenbrainz_user": "a", "listenbrainz_token": "••••"}),
])
def test_a_masked_key_pasted_by_mistake(conn, web, service, fields):
    assert t("connection.odd_key") in unescape(press(client_for(conn), service, **fields).text)
    assert not web.calls


# --- safety ----------------------------------------------------------------


@pytest.mark.parametrize(("service", "url_key", "key", "extra"), [
    ("llm", "llm_base_url", "llm_api_key", {}),
    ("jellyfin", "jellyfin_url", "jellyfin_api_key", {"jellyfin_user": "a"}),
    ("slskd", "slskd_url", "slskd_api_key", {}),
])
def test_a_saved_key_is_never_sent_to_another_address(conn, web, service, url_key, key, extra):
    save_settings(conn, Settings.load(conn, {}), {url_key: "http://mine.test", key: "SECRET", **extra})
    evil = web.route(host="evil.test").respond(401)
    mine = web.route(host="mine.test").respond(401)
    client = client_for(conn)
    r = press(client, service, **{url_key: "http://evil.test", key: "", **extra})
    assert "✖" in r.text and "SECRET" not in r.text
    assert all("SECRET" not in str(c.request.headers.raw) for c in evil.calls)
    press(client, service, **{url_key: "http://mine.test/", key: "", **extra})  # same server: key reused
    assert any("SECRET" in str(c.request.headers.raw) for c in mine.calls)


def test_nothing_is_saved_by_a_test(conn, web):
    web.get(f"{LLM}/models").respond(json={"data": [{"id": "m1"}]})
    llm(client_for(conn), llm_model="m1")
    assert conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 0


def test_csrf_login_and_unknown_service(conn, web):
    client = client_for(conn)
    csrf(client, "/setup")
    assert press(client, "llm", token="wrong", llm_base_url=LLM).status_code == 400
    configure(conn)
    r = client_for(conn).post("/setup/test/llm", data={"csrf": "x"})
    assert r.status_code == 303 and r.headers["location"] == "/login"
    login(client)
    assert press(client, "nope").status_code == 404
    assert not web.calls


@pytest.mark.parametrize(("path", "services"), [
    ("/settings/general", {"listenbrainz"}), ("/settings/llm", {"llm"}), ("/settings/library", {"jellyfin", "slskd"}),
    ("/setup", {"listenbrainz", "llm", "jellyfin", "slskd"}),
])
def test_wizard_and_settings_show_one_button_per_service(conn, path, services):
    configure(conn)
    client = client_for(conn)
    login(client)
    page = client.get(path).text
    assert set(re.findall(r'hx-post="/setup/test/(\w+)"', page)) == services
    for service in services:
        assert f'id="test-{service}" role="status"' in page
