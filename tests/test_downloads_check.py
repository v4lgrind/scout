import httpx

from scout.downloads_check import check_downloads
from scout.i18n import t
from scout.settings import Settings
from web_helpers import client_for, configure, csrf


def slskd_and_jellyfin(put_status=404, folders=(), get_status=200):
    def handler(request):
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
