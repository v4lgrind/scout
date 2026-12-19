"""Notifications: a JSON webhook, and other services through Apprise URLs."""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass
from typing import Literal
from urllib.parse import urlsplit

import apprise
import httpx

from .settings import Settings

logger = logging.getLogger(__name__)

Event = Literal["playlist_published", "playlist_recreated", "run_failed", "housekeeping_error", "downloads_done", "test"]
WEBHOOK_TIMEOUT = 10


@dataclass(frozen=True)
class Notification:
    event: Event
    title: str
    message: str
    playlist_url: str | None = None
    tracks: int | None = None
    week: str | None = None


def _webhook(url: str, n: Notification) -> bool:
    try:
        resp = httpx.post(url, json=asdict(n), timeout=WEBHOOK_TIMEOUT)
        resp.raise_for_status()
        return True
    except Exception as exc:  # noqa: BLE001 — a broken webhook must never break a run
        # Never log the URL: it often carries a token.
        logger.error("Webhook notification failed (%s)", type(exc).__name__)
        return False


def _services(raw: str, n: Notification) -> bool:
    urls = [u for u in re.split(r"[,\s]+", raw) if u]
    if not urls:
        return False
    try:
        app = apprise.Apprise()
        for url in urls:
            app.add(url)
        return bool(app.notify(title=n.title, body=n.message))
    except Exception as exc:  # noqa: BLE001 — a broken notifier must never break a run
        # Never log the URLs (they embed credentials) nor the exception text, which may echo them.
        logger.error("Notification failed (%s)", type(exc).__name__)
        return False


def _label(url: str, webhook: bool = False) -> str:
    """A name safe to show: the webhook's host, or the service's scheme (never paths or tokens)."""
    parts = urlsplit(url)
    if webhook:
        return f"webhook ({parts.hostname})" if parts.hostname else "webhook"
    return parts.scheme or "?"


def deliver(settings: Settings, n: Notification) -> list[tuple[str, bool]]:
    """Send to each configured destination, one by one: [(label, delivered)]."""
    results: list[tuple[str, bool]] = []
    webhook = str(settings.get("webhook_url") or "").strip()
    if webhook:
        results.append((_label(webhook, webhook=True), _webhook(webhook, n)))
    for url in re.split(r"[,\s]+", str(settings.get("notify_urls") or "")):
        if url:
            results.append((_label(url), _services(url, n)))
    return results


def send(settings: Settings, n: Notification) -> bool:
    """Send to the webhook and to the other services; True if at least one got it."""
    return any(ok for _, ok in deliver(settings, n))


def preview(url: str) -> str:
    """A saved URL without its secret parts: scheme and host only ("https://host/•••", "ntfy://•••")."""
    parts = urlsplit(url.strip())
    if not parts.scheme:
        return "•••"
    if parts.scheme in ("http", "https") and parts.hostname:
        rest = "/•••" if (parts.path.strip("/") or parts.query) else ""
        return f"{parts.scheme}://{parts.hostname}{rest}"
    return f"{parts.scheme}://•••"


def preview_all(raw: str) -> str:
    return " ".join(preview(u) for u in re.split(r"[,\s]+", raw) if u)
