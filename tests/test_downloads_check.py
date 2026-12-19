import httpx

from scout.downloads_check import check_downloads
from scout.i18n import t
from scout.settings import Settings, save_settings
from web_helpers import client_for, configure, csrf


def slskd_and_jellyfin(put_status=404, folders=(), get_status=200, version="0.26.2.0"):
    def handler(request):
        if request.url.path == "/api/v0/application":
            return httpx.Response(200, json={"version": {"current": version}})
        if request.url.path == "/api/v0/searches":
            return httpx.Response(get_status, json=[])
        if request.url.path.startswith("/api/v0/searches/"):
            return httpx.Response(put_status)
        if request.url.path == "/Library/VirtualFolders":
            return httpx.Response(200, json=[{"Name": "Découvertes", "Locations": list(folders)}])
        return httpx.Response(404)

    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


def settings(conn, tmp_path, **extra):
    (tmp_path / "slskd").mkdir(exist_ok=True)
    (tmp_path / "discoveries").mkdir(exist_ok=True)
    env = {"SLSKD_URL": "http://slskd:5030", "SLSKD_API_KEY": "k",
           "SLSKD_DOWNLOADS_PATH": str(tmp_path / "slskd"), "DISCOVERIES_PATH": f"{tmp_path / 'discoveries'}/",
           "JELLYFIN_URL": "http://jf", "JELLYFIN_API_KEY": "j", "JELLYFIN_USER": "alice", **extra}
    return Settings.load(conn, env)


def results(conn, tmp_path, **kw):
    extra = {k: kw.pop(k) for k in list(kw) if k.isupper()}
    kw.setdefault("folders", (str(tmp_path / "discoveries"),))
    return check_downloads(settings(conn, tmp_path, **extra), slskd_and_jellyfin(**kw))


def test_everything_ready(conn, tmp_path):
    checks = results(conn, tmp_path)
    assert [ok for _label, ok, _detail in checks] == [True, True, True, True]


def test_read_only_key_and_missing_jellyfin_library_are_reported(conn, tmp_path):
    checks = results(conn, tmp_path, put_status=403, folders=("/music",))
    assert [ok for _label, ok, _detail in checks] == [False, True, True, False]
    assert checks[0][2] == t("downloads.check.read_only")
    assert checks[3][2] == t("downloads.check.no_library", path=f"{tmp_path / 'discoveries'}/")


def test_unmounted_folders_are_reported(conn, tmp_path):
    checks = results(conn, tmp_path, SLSKD_DOWNLOADS_PATH="/nowhere/slskd")
    assert checks[1][1] is False and checks[1][2] == t("downloads.check.not_mounted", path="/nowhere/slskd")


def test_slskd_not_configured_says_so(conn, tmp_path):
    checks = check_downloads(Settings.load(conn, {}), slskd_and_jellyfin())
    assert checks == [(t("downloads.check.slskd"), False, t("downloads.check.slskd_missing"))]


def test_button_on_the_library_tab_shows_each_result(conn, tmp_path):
    configure(conn, password=None)
    env = {"AUTH_DISABLED": "true", "SLSKD_URL": "http://slskd:5030", "SLSKD_API_KEY": "k",
           "SLSKD_DOWNLOADS_PATH": "/nowhere"}
    client = client_for(conn, env, http_factory=slskd_and_jellyfin(get_status=401))
    page = client.get("/settings/library").text
    assert 'action="/downloads/test"' in page
    r = client.post("/downloads/test", data={"csrf": csrf(client, "/settings/library")})
    assert r.status_code == 303 and r.headers["location"] == "/settings/library"
    page = client.get("/settings/library").text
    assert t("downloads.check.bad_key") in page and t("downloads.check.not_mounted", path="/nowhere") in page


def test_wizard_refuses_a_read_only_slskd_key(conn):
    from test_web_setup import setup_form

    def handler(request):
        if request.url.path == "/1/validate-token":
            return httpx.Response(200, json={"valid": True, "user_name": "alice"})
        if request.url.path == "/api/v0/application":
            return httpx.Response(200, json={"version": {"current": "0.26.2.0"}})
        if request.url.path == "/api/v0/searches":
            return httpx.Response(200, json=[])
        if request.url.path.startswith("/api/v0/searches/"):
            return httpx.Response(403)
        return httpx.Response(200, json={"data": [{"id": "m1"}]})

    client = client_for(conn, {}, http_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    form = {**setup_form(csrf(client, "/setup")), "slskd_url": "http://slskd:5030", "slskd_api_key": "ro"}
    r = client.post("/setup", data=form)
    assert r.status_code == 200 and t("downloads.check.read_only") in r.text
    assert not Settings.load(conn, {}).has("slskd_url")


def wizard_handler(searches_status=200, put_status=404, seen=None):
    def handler(request):
        if seen is not None:
            seen.append((request.url.host, request.headers.get("X-API-Key")))
        if request.url.path == "/1/validate-token":
            return httpx.Response(200, json={"valid": True, "user_name": "alice"})
        if request.url.path == "/api/v0/application":
            return httpx.Response(200, json={"version": {"current": "0.26.2.0"}})
        if request.url.path == "/api/v0/searches":
            return httpx.Response(searches_status, json=[])
        if request.url.path.startswith("/api/v0/searches/"):
            return httpx.Response(put_status)
        return httpx.Response(200, json={"data": [{"id": "m1"}]})

    return lambda: httpx.Client(transport=httpx.MockTransport(handler))


def test_wizard_refuses_a_key_slskd_rejects(conn):
    from test_web_setup import setup_form

    client = client_for(conn, {}, http_factory=wizard_handler(searches_status=401))
    form = {**setup_form(csrf(client, "/setup")), "slskd_url": "http://slskd:5030", "slskd_api_key": "bad"}
    assert t("downloads.check.bad_key") in client.post("/setup", data=form).text


def test_wizard_is_not_blocked_by_an_env_locked_slskd_that_is_down(conn):
    from test_web_setup import setup_form

    env = {"SLSKD_URL": "http://slskd:5030", "SLSKD_API_KEY": "k"}
    client = client_for(conn, env, http_factory=wizard_handler(searches_status=503))
    r = client.post("/setup", data=setup_form(csrf(client, "/setup")))
    assert r.status_code == 303


def test_a_stored_slskd_key_never_goes_to_a_new_url(conn):
    from test_web_setup import setup_form

    save_settings(conn, Settings.load(conn, {}), {"slskd_url": "http://slskd:5030", "slskd_api_key": "stored-key"})
    seen = []
    client = client_for(conn, {}, http_factory=wizard_handler(seen=seen))
    form = {**setup_form(csrf(client, "/setup")), "slskd_url": "http://elsewhere:5030"}
    r = client.post("/setup", data=form)
    assert r.status_code == 200 and t("setup.error.required") in r.text
    assert ("elsewhere", "stored-key") not in seen
    # Saved from the Library tab, a new URL without a new key drops the stored key.
    save_settings(conn, Settings.load(conn, {}), {"slskd_url": "http://elsewhere:5030"})
    assert not Settings.load(conn, {}).has("slskd_api_key")


def test_folders_scout_cannot_write_to_are_reported(conn, tmp_path):
    (tmp_path / "discoveries").mkdir()
    (tmp_path / "discoveries").chmod(0o500)
    try:
        checks = results(conn, tmp_path)
    finally:
        (tmp_path / "discoveries").chmod(0o700)
    path = f"{tmp_path / 'discoveries'}/"
    assert checks[2] == (t("downloads.check.discoveries"), False, t("downloads.check.read_only_folder", path=path))


def test_jellyfin_not_answering_is_reported_without_its_url(conn, tmp_path):
    def handler(request):
        if request.url.path.startswith("/api/v0/searches"):
            return httpx.Response(200 if request.url.path == "/api/v0/searches" else 404, json=[])
        return httpx.Response(401)

    s = settings(conn, tmp_path, JELLYFIN_URL="http://user:secret@jf")
    checks = check_downloads(s, lambda: httpx.Client(transport=httpx.MockTransport(handler)))
    assert checks[3] == (t("downloads.check.jellyfin"), False, t("downloads.check.jellyfin_unreachable"))


def test_downloads_test_needs_the_csrf_token(conn):
    configure(conn, password=None)
    client = client_for(conn, {"AUTH_DISABLED": "true"})
    assert client.post("/downloads/test", data={}).status_code in (400, 403)


def test_a_library_on_a_parent_folder_holds_the_discoveries(conn, tmp_path):
    checks = results(conn, tmp_path, folders=(str(tmp_path),))
    assert checks[3][1] is True


def test_an_old_slskd_is_reported(conn, tmp_path):
    _label, ok, detail = results(conn, tmp_path, version="0.25.1.0")[0]
    assert ok is False and detail == t("downloads.check.too_old")
