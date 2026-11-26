import apprise

from music_recommander import notify
from music_recommander.db import connect, migrate
from music_recommander.settings import Settings

ENV = {"LISTENBRAINZ_USER": "me", "LISTENBRAINZ_TOKEN": "tok", "LLM_MODEL": "model"}


def settings(**extra):
    conn = connect(":memory:")
    migrate(conn)
    return Settings.load(conn, {**ENV, **extra})


def test_notify_noop_without_urls(monkeypatch):
    monkeypatch.setattr(apprise, "Apprise", lambda: (_ for _ in ()).throw(AssertionError("used")))
    assert notify.send(settings(), "t", "b") is False


def test_notify_sends_to_each_url(monkeypatch):
    calls = []

    class Fake:
        def add(self, url):
            calls.append(("add", url))
            return True

        def notify(self, title, body):
            calls.append(("notify", title, body))
            return True

    monkeypatch.setattr(apprise, "Apprise", Fake)
    assert notify.send(settings(NOTIFY_URLS="json://a, json://b\njson://c"), "T", "B") is True
    assert calls == [
        ("add", "json://a"), ("add", "json://b"), ("add", "json://c"), ("notify", "T", "B"),
    ]


def test_notify_swallows_errors_without_logging_urls(monkeypatch, caplog):
    class Boom:
        def add(self, url):
            raise RuntimeError("bad")

        def notify(self, title, body):
            return True

    monkeypatch.setattr(apprise, "Apprise", Boom)
    assert notify.send(settings(NOTIFY_URLS="json://secret-host"), "T", "B") is False
    assert "secret-host" not in caplog.text
