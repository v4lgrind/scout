"""Helpers shared by the web tests: a configured app and a logged-in client."""

import re

from fastapi.testclient import TestClient

from music_recommander.db import kv_set
from music_recommander.settings import Settings, save_settings
from music_recommander.web import auth
from music_recommander.web.app import create_app

PASSWORD = "secret-pw"


def client_for(conn, environ=None, scheduler=None, runner=None):
    app = create_app(conn, runner, environ or {}, scheduler=scheduler)
    return TestClient(app, follow_redirects=False)


def csrf(client, path):
    page = client.get(path)
    assert page.status_code == 200, page.text
    return re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)


def configure(conn, password=PASSWORD):
    save_settings(
        conn,
        Settings.load(conn, {}),
        {"listenbrainz_user": "alice", "listenbrainz_token": "tok-123", "llm_model": "m1"},
    )
    if password:
        kv_set(conn, auth.PASSWORD_KEY, auth.hash_password(password))


def login(client):
    token = csrf(client, "/login")
    r = client.post("/login", data={"csrf": token, "username": "admin", "password": PASSWORD})
    assert r.status_code == 303


def logged_in_client(conn, runner=None):
    configure(conn)
    client = client_for(conn, runner=runner)
    login(client)
    return client
