#!/usr/bin/env python3
"""Mesure combien de morceaux d'une playlist ListenBrainz ton slskd peut trouver, sans rien télécharger.

Usage (Python 3.10+, aucune dépendance) :
    SLSKD_URL=http://localhost:5030 python3 slskd_check.py <URL ou MBID de la playlist>
La clé API slskd est lue dans SLSKD_API_KEY, ou demandée si elle est absente.
    python3 slskd_check.py --self-test   vérifie la logique de choix des fichiers
"""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

LISTENBRAINZ_API = "https://api.listenbrainz.org/1"
USER_AGENT = "scout-slskd-check/0.1"
SEARCH_TIMEOUT_MS = 15_000
SEARCH_WAIT_S = 25
PARALLEL_SEARCHES = 3
MIN_MP3_BITRATE = 256
MAX_DURATION_GAP_S = 10

# Même liste que scout.normalize.is_variant : remix, live et autres versions.
VARIANT_WORDS = re.compile(
    r"\b(remix|rmx|rework|bootleg|live|acoustic|unplugged|instrumental|karaoke|a ?cappella|acapella"
    r"|demo|cover|sped up|slowed|nightcore|reverb)\b"
)


@dataclass
class Track:
    artist: str
    title: str
    duration_s: int | None


@dataclass
class Result:
    track: Track
    best: str | None  # "flac", "mp3" ou None
    reason: str


# --- Comparaison de textes ---------------------------------------------------------------


def fold(text: str) -> str:
    """Met le texte en minuscules sans accents ni ponctuation, pour comparer des noms."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.casefold().replace("&", " and ").replace("'", "").replace("’", "")
    return re.sub(r"[\W_]+", " ", text).strip()


def words(text: str) -> set[str]:
    """Donne l'ensemble des mots d'un texte normalisé."""
    return set(fold(text).split())


def title_without_brackets(title: str) -> str:
    """Retire les parties entre parenthèses ou crochets d'un titre ("Song (Remastered)" → "Song")."""
    return re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title)


def is_variant(text: str) -> bool:
    """Dit si le texte désigne une autre version du morceau (remix, live…)."""
    return bool(VARIANT_WORDS.search(fold(text)))


# --- Choix du fichier --------------------------------------------------------------------


def file_basename(path: str) -> str:
    """Donne le nom du fichier sans dossier ni extension (slskd renvoie des chemins Windows)."""
    name = re.split(r"[\\/]", path)[-1]
    return name.rsplit(".", 1)[0]


def file_matches_track(path: str, length_s: int | None, track: Track) -> bool:
    """Dit si un fichier Soulseek correspond au morceau : titre, artiste, version et durée."""
    basename = file_basename(path)
    if not words(title_without_brackets(track.title)) <= words(basename):
        return False
    if not words(track.artist) - {"the"} <= words(path):
        return False
    if is_variant(basename) and not is_variant(track.title):
        return False
    duration_unknown = not (track.duration_s and length_s)
    return duration_unknown or abs(track.duration_s - length_s) <= MAX_DURATION_GAP_S


def file_quality(file: dict) -> str | None:
    """Classe un fichier : "flac", "mp3" (≥ 256 kbps) ou None s'il n'est pas acceptable."""
    extension = (file.get("extension") or file.get("filename", "").rsplit(".", 1)[-1]).lower()
    if extension == "flac":
        return "flac"
    if extension == "mp3" and (file.get("bitRate") or 0) >= MIN_MP3_BITRATE:
        return "mp3"
    return None


def best_quality(responses: list[dict], track: Track) -> tuple[str | None, str]:
    """Donne la meilleure qualité trouvée pour le morceau parmi les réponses slskd, et pourquoi."""
    if not responses:
        return None, "aucun résultat"
    found_match = False
    qualities = set()
    for response in responses:
        for file in response.get("files", []):
            if file.get("isLocked"):
                continue
            if not file_matches_track(file.get("filename", ""), file.get("length"), track):
                continue
            found_match = True
            quality = file_quality(file)
            if quality:
                qualities.add(quality)
    if "flac" in qualities:
        return "flac", "ok"
    if "mp3" in qualities:
        return "mp3", "ok"
    if found_match:
        return None, "qualité trop basse"
    return None, "aucun fichier correspondant"


# --- Appels HTTP -------------------------------------------------------------------------


def http_json(method: str, url: str, headers: dict | None = None, body: dict | None = None):
    """Envoie une requête HTTP et renvoie la réponse JSON ; une lecture (GET) ratée est retentée 2 fois."""
    attempts = 3 if method == "GET" else 1
    for attempt in range(1, attempts + 1):
        try:
            return send_request(method, url, headers, body)
        except (OSError, ValueError):
            if attempt == attempts:
                raise
            time.sleep(2 * attempt)


def send_request(method: str, url: str, headers: dict | None, body: dict | None):
    """Envoie une seule requête HTTP et décode sa réponse JSON (None si elle est vide)."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("User-Agent", USER_AGENT)
    request.add_header("Accept", "application/json")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def playlist_mbid(argument: str) -> str:
    """Extrait le MBID d'une URL de playlist ListenBrainz (ou le renvoie tel quel)."""
    match = re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", argument)
    if not match:
        sys.exit(f"Pas de MBID de playlist dans : {argument}")
    return match.group(0)


def recording_mbid(item: dict) -> str:
    """Extrait le MBID du morceau d'une entrée de playlist ListenBrainz."""
    identifier = item.get("identifier")
    identifier = identifier[0] if isinstance(identifier, list) else identifier or ""
    return identifier.rstrip("/").rsplit("/", 1)[-1]


def recording_durations_s(mbids: list[str]) -> dict[str, int]:
    """Donne la durée de chaque morceau en secondes, en une seule requête ListenBrainz."""
    data = http_json("GET", f"{LISTENBRAINZ_API}/metadata/recording/?recording_mbids={','.join(mbids)}")
    durations = {}
    for mbid, metadata in (data or {}).items():
        length_ms = (metadata.get("recording") or {}).get("length")
        if length_ms:
            durations[mbid] = round(length_ms / 1000)
    return durations


def playlist_tracks(mbid: str) -> list[Track]:
    """Lit les morceaux de la playlist ListenBrainz, avec leur durée."""
    items = http_json("GET", f"{LISTENBRAINZ_API}/playlist/{mbid}")["playlist"]["track"]
    mbids = [recording_mbid(item) for item in items]
    durations = recording_durations_s([m for m in mbids if m])
    return [Track(item.get("creator", ""), item.get("title", ""), durations.get(m))
            for item, m in zip(items, mbids)]


class Slskd:
    """Accès minimal à l'API de slskd : lancer une recherche et lire ses réponses."""

    def __init__(self, base_url: str, api_key: str):
        self.base = base_url.rstrip("/") + "/api/v0"
        self.headers = {"X-API-Key": api_key}

    def search(self, text: str) -> list[dict]:
        """Lance une recherche, attend qu'elle se termine, renvoie les réponses puis l'efface."""
        search = http_json("POST", f"{self.base}/searches", self.headers,
                           {"searchText": text, "searchTimeout": SEARCH_TIMEOUT_MS})
        search_id = search["id"]
        deadline = time.monotonic() + SEARCH_WAIT_S
        while time.monotonic() < deadline:
            time.sleep(3)
            if http_json("GET", f"{self.base}/searches/{search_id}", self.headers).get("isComplete"):
                break
        responses = http_json("GET", f"{self.base}/searches/{search_id}/responses", self.headers) or []
        http_json("DELETE", f"{self.base}/searches/{search_id}", self.headers)
        return responses


# --- Programme ---------------------------------------------------------------------------


def check_track(slskd: Slskd, track: Track) -> Result:
    """Cherche un morceau dans slskd et note la meilleure qualité trouvée."""
    query = f"{track.artist} {title_without_brackets(track.title)}"
    try:
        responses = slskd.search(" ".join(query.split()))
    except OSError as error:
        return Result(track, None, f"erreur slskd : {error}")
    best, reason = best_quality(responses, track)
    return Result(track, best, reason)


def print_report(results: list[Result]) -> None:
    """Affiche le détail par morceau puis le taux de réussite."""
    for result in results:
        mark = {"flac": "FLAC", "mp3": "MP3 "}.get(result.best, " ✖  ")
        detail = "" if result.best else f"  ({result.reason})"
        print(f"{mark}  {result.track.artist} — {result.track.title}{detail}")
    found = sum(1 for r in results if r.best)
    flac = sum(1 for r in results if r.best == "flac")
    total = len(results) or 1
    print(f"\nTrouvés : {found}/{len(results)} ({found * 100 // total} %), dont FLAC : {flac}")


def self_test() -> None:
    """Vérifie la logique de choix des fichiers sur des cas connus."""
    track = Track("Daft Punk", "One More Time", 320)
    good = {"filename": "@@x\\Music\\Daft Punk\\Discovery\\01 - One More Time.flac", "length": 321}
    remix = {"filename": "@@x\\Daft Punk\\One More Time (Club Remix).flac", "length": 320}
    other = {"filename": "@@x\\Daft Punk\\Aerodynamic.flac", "length": 320}
    low_mp3 = {"filename": "@@x\\Daft Punk\\One More Time.mp3", "bitRate": 128, "length": 320}
    long_edit = {"filename": "@@x\\Daft Punk\\One More Time.flac", "length": 600}
    assert best_quality([{"files": [good]}], track) == ("flac", "ok")
    assert best_quality([{"files": [remix, other]}], track)[0] is None
    assert best_quality([{"files": [low_mp3]}], track) == (None, "qualité trop basse")
    assert best_quality([{"files": [long_edit]}], track)[0] is None
    assert best_quality([], track) == (None, "aucun résultat")
    assert playlist_mbid("https://listenbrainz.org/playlist/9e5e3a2c-cf77-457b-8984-00046b45019f/") \
        == "9e5e3a2c-cf77-457b-8984-00046b45019f"
    print("self-test ok")


def main() -> None:
    """Lit la playlist, cherche chaque morceau dans slskd et affiche le bilan."""
    if sys.argv[1:] == ["--self-test"]:
        self_test()
        return
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    base_url = os.environ.get("SLSKD_URL", "http://localhost:5030")
    api_key = os.environ.get("SLSKD_API_KEY") or getpass.getpass("Clé API slskd : ")
    tracks = playlist_tracks(playlist_mbid(sys.argv[1]))
    print(f"{len(tracks)} morceaux, recherche dans slskd ({base_url})…\n")
    slskd = Slskd(base_url, api_key)
    with ThreadPoolExecutor(PARALLEL_SEARCHES) as pool:
        results = list(pool.map(lambda track: check_track(slskd, track), tracks))
    print_report(results)


if __name__ == "__main__":
    main()
