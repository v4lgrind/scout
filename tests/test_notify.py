import json

import apprise
import httpx
import respx

from scout import notify
from scout.db import connect, migrate
from scout.notify import Notification
from scout.settings import Settings

ENV = {"LISTENBRAINZ_USER": "me", "LISTENBRAINZ_TOKEN": "tok", "LLM_MODEL": "model"}
N = Notification("playlist_published", "T", "B", "https://lb/p", 50, "2026-W49")


def settings(**extra):
    conn = connect(":memory:")
    migrate(conn)
    return Settings.load(conn, {**ENV, **extra})


def test_notify_noop_without_destinations(monkeypatch):
    monkeypatch.setattr(apprise, "Apprise", lambda: (_ for _ in ()).throw(AssertionError("used")))
    assert notify.send(settings(), N) is False


@respx.mock
def test_webhook_receives_the_event_as_json():
    route = respx.post("https://hooks.example/scout").respond(204)
    assert notify.send(settings(WEBHOOK_URL="https://hooks.example/scout"), N) is True
    assert json.loads(route.calls[0].request.content) == {
        "event": "playlist_published", "title": "T", "message": "B",
        "playlist_url": "https://lb/p", "tracks": 50, "week": "2026-W49",
    }


@respx.mock
def test_webhook_failure_is_swallowed_without_logging_the_url(caplog):
    respx.post("https://hooks.example/secret-token").mock(side_effect=httpx.ConnectError("down"))
    assert notify.send(settings(WEBHOOK_URL="https://hooks.example/secret-token"), N) is False
    assert "secret-token" not in caplog.text


def test_other_services_get_title_and_message(monkeypatch):
    calls = []

    class Fake:
        def add(self, url):
            calls.append(("add", url))
            return True

        def notify(self, title, body):
            calls.append(("notify", title, body))
            return True

    monkeypatch.setattr(apprise, "Apprise", Fake)
    assert notify.send(settings(NOTIFY_URLS="ntfy://a, discord://b\ngotify://c"), N) is True
    # One send per URL, so a failing service can be named.
    assert calls == [
        ("add", "ntfy://a"), ("notify", "T", "B"),
        ("add", "discord://b"), ("notify", "T", "B"),
        ("add", "gotify://c"), ("notify", "T", "B"),
    ]


def test_other_services_errors_are_swallowed_without_logging_urls(monkeypatch, caplog):
    class Boom:
        def add(self, url):
            raise RuntimeError("bad")

        def notify(self, title, body):
            return True

    monkeypatch.setattr(apprise, "Apprise", Boom)
    assert notify.send(settings(NOTIFY_URLS="ntfy://secret-host"), N) is False
    assert "secret-host" not in caplog.text


def test_preview_hides_paths_and_tokens():
    from scout.notify import preview_all

    assert preview_all("https://n8n.example.com/webhook/secret-key") == "https://n8n.example.com/•••"
    assert preview_all("https://hooks.example.com") == "https://hooks.example.com"
    assert preview_all("ntfy://my-topic discord://123/tok\ntgram://bot/chat") == "ntfy://••• discord://••• tgram://•••"
