"""The "Test downloads" button: is everything Scout needs to download and file tracks in place?"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path

import httpx

from scout.i18n import t
from scout.library import JellyfinLibrary, LibraryUnavailable
from scout.settings import Settings
from scout.slskd import SlskdClient, SlskdError, SlskdTooOld

logger = logging.getLogger(__name__)

Check = tuple[str, bool, str]  # label, passed, detail


def slskd_check(http: httpx.Client, url: str, api_key: str) -> Check:
    """slskd answers and the key may search and download (read-write role)."""
    label = t("downloads.check.slskd")
    try:
        SlskdClient(http, url, api_key).check()
    except SlskdTooOld:
        return label, False, t("downloads.check.too_old")
    except SlskdError as exc:
        if exc.status == 403:
            return label, False, t("downloads.check.read_only")
        if exc.status == 401:
            return label, False, t("downloads.check.bad_key")
        logger.info("slskd check failed: %s", exc)
        return label, False, t("downloads.check.unreachable")
    return label, True, t("downloads.check.ok")


def _folder(label: str, path: str) -> Check:
    folder = Path(path)
    if not folder.is_dir():
        return label, False, t("downloads.check.not_mounted", path=path)
    if not os.access(folder, os.W_OK):
        return label, False, t("downloads.check.read_only_folder", path=path)
    return label, True, t("downloads.check.ok")


def _jellyfin_library(settings: Settings, http: httpx.Client) -> Check:
    """A Jellyfin library has the discoveries folder as one of its locations (same path in both)."""
    label = t("downloads.check.jellyfin")
    if not settings.library_configured():
        return label, False, t("downloads.check.jellyfin_missing")
    wanted = str(settings.get("discoveries_path")).rstrip("/")
    library = JellyfinLibrary(http, str(settings.get("jellyfin_url")), str(settings.get("jellyfin_api_key")),
                              str(settings.get("jellyfin_user")), wanted)
    try:
        folders = library.virtual_folders()
    except LibraryUnavailable as exc:
        logger.info("Jellyfin check failed: %s", exc)
        return label, False, t("downloads.check.jellyfin_unreachable")
    locations = [
        str(loc).rstrip("/")
        for folder in folders if isinstance(folder, dict)
        for loc in folder.get("Locations") or []
    ]
    if not any(wanted == loc or wanted.startswith(loc + "/") for loc in locations):
        return label, False, t("downloads.check.no_library", path=str(settings.get("discoveries_path")))
    return label, True, t("downloads.check.ok")


def check_downloads(settings: Settings, http_factory: Callable[[], httpx.Client]) -> list[Check]:
    if not settings.slskd_configured():
        return [(t("downloads.check.slskd"), False, t("downloads.check.slskd_missing"))]
    with http_factory() as http:
        return [
            slskd_check(http, str(settings.get("slskd_url")), str(settings.get("slskd_api_key"))),
            # Scout moves files out of slskd's folder, so it needs write access there too.
            _folder(t("downloads.check.slskd_folder"), str(settings.get("slskd_downloads_path"))),
            _folder(t("downloads.check.discoveries"), str(settings.get("discoveries_path"))),
            _jellyfin_library(settings, http),
        ]
