"""Housekeeping of the discoveries folder: move favorites to the library, delete old downloads.

The folder must be mounted at the same path in Scout and in Jellyfin, so the paths Jellyfin
reports are the paths Scout sees on disk.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from .db import kv_get, kv_set
from .learning import update_observations
from .models import LibTrack
from .settings import Settings

logger = logging.getLogger(__name__)

REPORT_KEY = "housekeeping_report"
MODES = ("off", "dry_run", "on")
AUDIO_EXTENSIONS = frozenset(
    {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus", ".wav", ".wma", ".aiff", ".aif",
     ".ape", ".wv", ".alac", ".dsf", ".mka", ".webm"}
)
# Jellyfin scans asynchronously: how long to wait for moved favorites to reappear.
FAVORITE_WAIT_S = 600
FAVORITE_POLL_S = 30

Arrival = Callable[[Path], float]


class ManagedLibrary(Protocol):
    def tracks(self) -> list[LibTrack]: ...

    def refresh(self) -> None: ...

    def set_favorite(self, item_id: str) -> None: ...


@dataclass
class Plan:
    moves: list[tuple[str, str]] = field(default_factory=list)  # (source, destination)
    deletes: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)  # (path, reason)
    favorites_kept: int = 0


@dataclass
class Report(Plan):
    mode: str = "dry_run"
    at: int = 0
    errors: list[str] = field(default_factory=list)


def arrival_time(path: Path) -> float:
    """When the file arrived in the folder: ctime changes on creation and on move, not on reads."""
    return path.stat().st_ctime


def is_audio(path: Path) -> bool:
    return path.suffix.lower() in AUDIO_EXTENSIONS


def _audio_files(root: Path) -> list[Path]:
    out = []
    for folder, _dirs, files in os.walk(root):
        out.extend(Path(folder) / f for f in files if is_audio(Path(f)))
    return sorted(out)


def _destination(dest: Path, rel: Path) -> Path:
    """``dest/rel``, reusing an existing top folder whose name only differs by case."""
    first, rest = rel.parts[0], rel.parts[1:]
    if dest.is_dir():
        for entry in dest.iterdir():
            if entry.is_dir() and entry.name.casefold() == first.casefold():
                first = entry.name
                break
    return dest.joinpath(first, *rest)


def plan(
    root: Path,
    favorites: set[str],
    now: float,
    min_age_s: float,
    dest: Path | None,
    arrival: Arrival = arrival_time,
) -> Plan:
    out = Plan()
    for path in _audio_files(root):
        if str(path) in favorites:
            if dest is None:
                out.favorites_kept += 1
                continue
            target = _destination(dest, path.relative_to(root))
            if target.exists():
                out.skipped.append((str(path), "destination exists"))
            else:
                out.moves.append((str(path), str(target)))
        elif now - arrival(path) >= min_age_s:
            out.deletes.append(str(path))
    return out


def _prune(root: Path) -> None:
    """Remove folders left without audio files (with their covers and lyrics), bottom-up."""
    for folder, dirs, files in os.walk(root, topdown=False):
        here = Path(folder)
        if here == root or any(is_audio(Path(f)) for f in files):
            continue
        if any((here / d).exists() for d in dirs):
            continue
        shutil.rmtree(here, ignore_errors=True)


def apply(p: Plan, root: Path) -> list[str]:
    errors: list[str] = []
    for src, dst in p.moves:
        try:
            Path(dst).parent.mkdir(parents=True, exist_ok=True)
            if Path(dst).exists():
                raise FileExistsError(dst)
            shutil.move(src, dst)
        except OSError as exc:
            errors.append(f"move {src}: {exc}")
    for path in p.deletes:
        try:
            os.remove(path)
        except OSError as exc:
            errors.append(f"delete {path}: {exc}")
    _prune(root)
    return errors


def _restore_favorites(
    library: ManagedLibrary, moved: list[str], wait_s: float, sleep: Callable[[float], None]
) -> list[str]:
    """Jellyfin gives moved files a new id without the heart: put it back."""
    pending = set(moved)
    library.refresh()
    attempts = 1 + int(wait_s // FAVORITE_POLL_S)
    for attempt in range(attempts):
        if attempt:
            sleep(FAVORITE_POLL_S)
        for track in library.tracks():
            if track.path in pending and track.item_id:
                library.set_favorite(track.item_id)
                pending.discard(track.path)
        if not pending:
            return []
    return [f"favorite not restored (not found in Jellyfin yet): {p}" for p in sorted(pending)]


def _store(conn: sqlite3.Connection, report: Report, root: Path) -> None:
    def rel(p: str) -> str:
        try:
            return str(Path(p).relative_to(root))
        except ValueError:
            return p

    data = asdict(report)
    data["moves"] = [[rel(s), d] for s, d in report.moves]
    data["deletes"] = [rel(p) for p in report.deletes]
    data["skipped"] = [[rel(p), why] for p, why in report.skipped]
    kv_set(conn, REPORT_KEY, json.dumps(data))


def run(
    conn: sqlite3.Connection,
    library: ManagedLibrary,
    root: Path,
    mode: str,
    now: float,
    keep_days: int,
    dest: Path | None,
    arrival: Arrival = arrival_time,
    sleep: Callable[[float], None] = time.sleep,
    wait_s: float = FAVORITE_WAIT_S,
) -> Report:
    """One housekeeping pass. ``dry_run`` only reports; ``on`` moves and deletes."""
    if mode not in ("dry_run", "on"):
        raise ValueError(f"housekeeping mode {mode!r} does not run")
    report = Report(mode=mode, at=int(now))
    try:
        if not root.is_dir():
            raise FileNotFoundError(f"discoveries folder {root} is not mounted in Scout")
        # Never delete without knowing the favorites: a library error stops everything.
        tracks = library.tracks()
        update_observations(conn, tracks, str(root), int(now))
        favorites = {t.path for t in tracks if t.favorite}
        p = plan(root, favorites, now, keep_days * 86400, dest, arrival)
        report.moves, report.deletes = p.moves, p.deletes
        report.skipped, report.favorites_kept = p.skipped, p.favorites_kept
        if mode == "on":
            report.errors = apply(p, root)
            moved = [d for _s, d in p.moves if Path(d).exists()]
            if moved:
                report.errors += _restore_favorites(library, moved, wait_s, sleep)
    except Exception as exc:
        logger.exception("Housekeeping failed")
        report.errors.append(str(exc) or type(exc).__name__)
    _store(conn, report, root)
    logger.info(
        "Housekeeping (%s): %d moved, %d deleted, %d errors",
        mode, len(report.moves), len(report.deletes), len(report.errors),
    )
    return report


def wipe(conn: sqlite3.Connection, library: ManagedLibrary, root: Path, now: float) -> Report:
    """Delete every downloaded file except favorites, whatever its age (used by Start over)."""
    report = Report(mode="wipe", at=int(now))
    try:
        if not root.is_dir():
            raise FileNotFoundError(f"discoveries folder {root} is not mounted in Scout")
        favorites = {t.path for t in library.tracks() if t.favorite}
        p = plan(root, favorites, now, float("-inf"), None)
        report.deletes, report.favorites_kept = p.deletes, p.favorites_kept
        report.errors = apply(p, root)
    except Exception as exc:
        logger.exception("Wiping the discoveries folder failed")
        report.errors.append(str(exc) or type(exc).__name__)
    return report


def configured_root(settings: Settings) -> Path:
    return Path(str(settings.get("jellyfin_explo_path") or "/"))


def run_configured(
    conn: sqlite3.Connection, settings: Settings, library: ManagedLibrary | None, now: float
) -> Report:
    """One pass with the stored settings; a missing Jellyfin configuration is reported."""
    mode = str(settings.get("housekeeping_mode"))
    if library is None:
        report = Report(mode=mode, at=int(now), errors=["Jellyfin is not configured"])
        _store(conn, report, configured_root(settings))
        return report
    keep = settings.get("keep_destination")
    return run(
        conn,
        library,
        configured_root(settings),
        mode,
        now,
        int(settings.get("housekeeping_days") or 30),
        Path(str(keep)) if keep else None,
    )


def load_report(conn: sqlite3.Connection) -> dict | None:
    raw = kv_get(conn, REPORT_KEY)
    return json.loads(raw) if raw else None
