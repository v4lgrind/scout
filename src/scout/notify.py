"""Notifications through Apprise."""

from __future__ import annotations

import logging
import re

import apprise

from .settings import Settings

logger = logging.getLogger(__name__)


def send(settings: Settings, title: str, body: str) -> bool:
    raw = settings.get("notify_urls")
    urls = [u for u in re.split(r"[,\s]+", str(raw or "")) if u]
    if not urls:
        return False
    try:
        app = apprise.Apprise()
        for url in urls:
            app.add(url)
        return bool(app.notify(title=title, body=body))
    except Exception as exc:  # noqa: BLE001 — a broken notifier must never break a run
        # Never log the URLs (they embed credentials) nor the exception text, which may echo them.
        logger.error("Notification failed (%s)", type(exc).__name__)
        return False
