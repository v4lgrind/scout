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
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

LISTENBRAINZ_API = "https://api.listenbrainz.org/1"
USER_AGENT = "scout-slskd-check/0.1"
SEARCH_TIMEOUT_MS = 15_000
SEARCH_WAIT_S = 45
STOP_WAIT_S = 15
RESPONSE_LIMIT = 100  # la recherche se termine dès 100 réponses
PARALLEL_SEARCHES = 3
MIN_MP3_BITRATE = 256
MAX_DURATION_GAP_S = 10
LOW_QUALITY = "qualité trop basse (MP3 < 256 kbps ou autre format)"
ERROR_PREFIX = "erreur slskd : "

# Copie de scout.normalize : _VARIANT, _LAST_DASH et is_variant (remix, live et autres versions).
VARIANT_WORDS = re.compile(
    r"\b(remix|rmx|rework|bootleg|live|acoustic|unplugged|instrumental|karaoke|a ?cappella|acapella"
    r"|demo|cover|sped up|slowed|nightcore|reverb)\b"
    r"|\b(?<!original )(club|extended|dub) mix\b"
)
LAST_DASH = re.compile(r"(.*) [-–—] (.*)", re.DOTALL)
# Ce qui sépare l'artiste principal des invités dans un crédit ("A feat. B", "A & B", "A x B").
CREDIT_SEPARATOR = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|&|x|vs\.?|with)\s+|,", re.IGNORECASE)
# Lettres que NFKD ne décompose pas.
EXTRA_FOLDS = str.maketrans({"ø": "o", "ł": "l", "đ": "d", "æ": "ae", "œ": "oe", "ß": "ss", "$": "s"})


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
    text = text.casefold().translate(EXTRA_FOLDS)
    text = text.replace("&", " and ").replace("'", "").replace("’", "")
    return re.sub(r"[\W_]+", " ", text).strip()


def words(text: str) -> set[str]:
    """Donne l'ensemble des mots d'un texte normalisé."""
    return set(fold(text).split())


def main_artist(credit: str) -> str:
    """Garde l'artiste principal d'un crédit ("Calvin Harris & Dua Lipa" → "Calvin Harris")."""
    return CREDIT_SEPARATOR.split(credit, maxsplit=1)[0]


def core_title(title: str) -> str:
    """Retire du titre les parties entre parenthèses et les invités ("Work feat. Drake" → "Work")."""
    without_brackets = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title)
    without_guests = re.split(r"\s+(?:feat\.?|ft\.?|featuring)\s+", without_brackets, flags=re.IGNORECASE)[0]
    return without_guests if fold(without_guests) else title  # "(Untitled)" garde ses parenthèses


def required_words(name: str) -> set[str]:
    """Donne les mots qui doivent figurer dans le fichier ; "the" est facultatif (sauf s'il est seul)."""
    all_words = words(name)
    return all_words - {"the"} or all_words


def is_variant(name: str) -> bool:
    """Dit si un titre ou nom de fichier désigne une autre version (« Song (Remix) », « Song - Live »).

    Comme dans Scout, seuls les parenthèses, crochets et la partie après le dernier tiret comptent :
    le groupe Live dans « Live - Lightning Crashes » n'en fait pas une version live."""
    tails = [a or b for a, b in re.findall(r"\(([^)]*)\)|\[([^\]]*)\]", name)]
    last_dash = LAST_DASH.fullmatch(name)
    if last_dash:
        tails.append(last_dash.group(2))
    return any(VARIANT_WORDS.search(fold(tail)) for tail in tails)


def search_text(track: Track) -> str:
    """Donne la recherche Soulseek : artiste principal et titre, sans ponctuation ni invités."""
    return f"{fold(main_artist(track.artist))} {fold(core_title(track.title))}"


# --- Choix du fichier --------------------------------------------------------------------


def file_basename(path: str) -> str:
    """Donne le nom du fichier sans dossier ni extension (slskd renvoie des chemins Windows)."""
    name = re.split(r"[\\/]", path)[-1]
    return name.rsplit(".", 1)[0]


def file_matches_track(path: str, length_s: int | None, track: Track) -> bool:
    """Dit si un fichier Soulseek correspond au morceau : titre, artiste, version et durée."""
    basename = file_basename(path)
    if not required_words(core_title(track.title)) <= words(basename):
        return False
    if not required_words(main_artist(track.artist)) <= words(path):
        return False
    if is_variant(basename) and not is_variant(track.title):
        return False
    duration_unknown = not (track.duration_s and length_s)
    return duration_unknown or abs(track.duration_s - length_s) <= MAX_DURATION_GAP_S


def file_quality(file: dict) -> str | None:
    """Classe un fichier : "flac", "mp3" (≥ 256 kbps) ou None s'il n'est pas acceptable."""
    extension = (file.get("extension") or file.get("filename", "").rsplit(".", 1)[-1]).lower().lstrip(".")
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
        return None, LOW_QUALITY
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
        self.start_lock = threading.Lock()  # slskd refuse (429) deux créations de recherche simultanées

    def check_access(self) -> None:
        """Arrête le script tout de suite si slskd est injoignable ou refuse la clé API."""
        try:
            http_json("GET", f"{self.base}/searches", self.headers)
        except (OSError, ValueError) as error:
            sys.exit(f"slskd injoignable ou clé API refusée ({self.base}) : {error}")

    def search(self, text: str) -> list[dict]:
        """Lance une recherche, attend qu'elle se termine, renvoie les réponses ; l'efface toujours."""
        search = self.start_search(text)
        url = f"{self.base}/searches/{search['id']}"
        try:
            if not self.wait_until_complete(url, SEARCH_WAIT_S):
                # slskd ne livre les réponses qu'une fois la recherche finie : on l'arrête et on attend.
                http_json("PUT", url, self.headers)
                self.wait_until_complete(url, STOP_WAIT_S)
            return http_json("GET", f"{url}/responses", self.headers) or []
        finally:
            try:
                http_json("DELETE", url, self.headers)
            except (OSError, ValueError):
                pass  # une recherche oubliée ne fausse pas le bilan

    def start_search(self, text: str) -> dict:
        """Crée la recherche, une à la fois, en réessayant tant que slskd répond 429 (occupé)."""
        with self.start_lock:
            for attempt in range(1, 6):
                try:
                    return http_json("POST", f"{self.base}/searches", self.headers,
                                     {"searchText": text, "searchTimeout": SEARCH_TIMEOUT_MS,
                                      "responseLimit": RESPONSE_LIMIT})
                except urllib.error.HTTPError as error:
                    if error.code != 429 or attempt == 5:
                        raise
                    time.sleep(attempt)

    def wait_until_complete(self, url: str, seconds: int) -> bool:
        """Attend la fin de la recherche, au plus `seconds` secondes ; dit si elle a fini."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            time.sleep(3)
            if (http_json("GET", url, self.headers) or {}).get("isComplete"):
                return True
        return False


# --- Programme ---------------------------------------------------------------------------


def check_track(slskd: Slskd, track: Track) -> Result:
    """Cherche un morceau dans slskd et note la meilleure qualité trouvée."""
    try:
        responses = slskd.search(search_text(track))
    except Exception as error:  # noqa: BLE001 — une erreur sur un morceau ne doit pas perdre les autres
        return Result(track, None, f"{ERROR_PREFIX}{type(error).__name__}: {error}")
    best, reason = best_quality(responses, track)
    return Result(track, best, reason)


def print_report(results: list[Result]) -> None:
    """Affiche le détail par morceau puis le taux de réussite, erreurs slskd mises à part."""
    for result in results:
        mark = {"flac": "FLAC", "mp3": "MP3 "}.get(result.best, " ✖  ")
        detail = "" if result.best else f"  ({result.reason})"
        print(f"{mark}  {result.track.artist} — {result.track.title}{detail}")
    errors = sum(1 for r in results if r.reason.startswith(ERROR_PREFIX))
    searched = len(results) - errors
    found = sum(1 for r in results if r.best)
    flac = sum(1 for r in results if r.best == "flac")
    rate = found * 100 // searched if searched else 0
    print(f"\nTrouvés : {found}/{searched} ({rate} %), dont FLAC : {flac}")
    if errors:
        print(f"{errors} morceau(x) en erreur slskd, exclus du taux : relance le script pour eux.")


def self_test() -> None:
    """Vérifie la logique de choix des fichiers sur des cas connus."""

    def best(track: Track, *files: dict) -> str | None:
        return best_quality([{"files": list(files)}], track)[0]

    def flac(path: str, length: int | None = 320, **extra) -> dict:
        return {"filename": path, "length": length, **extra}

    track = Track("Daft Punk", "One More Time", 320)
    assert best(track, flac("@@x\\Music\\Daft Punk\\Discovery\\01 - One More Time.flac", 321)) == "flac"
    assert best(track, flac("@@x\\Daft Punk\\One More Time (Club Remix).flac"),
                flac("@@x\\Daft Punk\\Aerodynamic.flac")) is None
    assert best(track, flac("@@x\\Daft Punk\\One More Time (Extended Mix).flac")) is None
    assert best(track, flac("@@x\\Daft Punk\\One More Time.flac", 600)) is None
    assert best(track, flac("@@x\\Daft Punk\\One More Time.flac", None)) == "flac"  # durée inconnue
    assert best(track, flac("@@x\\Daft Punk\\One More Time.flac", isLocked=True)) is None
    assert best(track, flac("@@x\\Daft Punk\\One More Time.flac", extension=".flac")) == "flac"
    assert best(track, flac("@@x\\Daft Punk\\One More Time.mp3", bitRate=320)) == "mp3"
    assert best_quality([{"files": [flac("@@x\\Daft Punk\\One More Time.mp3", bitRate=128)]}], track) \
        == (None, LOW_QUALITY)
    assert best_quality([], track) == (None, "aucun résultat")

    # Crédits à plusieurs artistes et invités : seul l'artiste principal est exigé.
    assert best(Track("Calvin Harris & Dua Lipa", "One Kiss", None), flac("@@x\\Calvin Harris\\One Kiss.flac")) == "flac"
    assert best(Track("Daft Punk feat. Romanthony", "One More Time", None),
                flac("@@x\\Daft Punk\\One More Time.flac")) == "flac"
    assert best(Track("Rihanna", "Work feat. Drake", None), flac("@@x\\Rihanna\\Work.flac")) == "flac"
    assert search_text(Track("Calvin Harris & Dua Lipa", "One Kiss (Remastered)", None)) == "calvin harris one kiss"

    # Noms piégeux : groupe nommé Live, titre « variante », accents, lettres non décomposées.
    assert best(Track("Live", "Lightning Crashes", None), flac("@@x\\Live\\Live - Lightning Crashes.flac")) == "flac"
    assert best(Track("Oasis", "Live Forever", None), flac("@@x\\Oasis\\Live Forever.flac")) == "flac"
    assert best(Track("Röyksopp", "Eple", None), flac("@@x\\Royksopp\\Eple.flac")) == "flac"
    assert best(Track("The Beatles", "Help!", None), flac("@@x\\Beatles\\Help.flac")) == "flac"

    assert recording_mbid({"identifier": ["https://musicbrainz.org/recording/abc"]}) == "abc"
    assert recording_mbid({"identifier": "https://musicbrainz.org/recording/abc/"}) == "abc"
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
    slskd = Slskd(base_url, api_key)
    slskd.check_access()
    tracks = playlist_tracks(playlist_mbid(sys.argv[1]))
    with_duration = sum(1 for track in tracks if track.duration_s)
    print(f"{len(tracks)} morceaux (durée connue pour {with_duration}), recherche dans slskd ({base_url})…\n")
    with ThreadPoolExecutor(PARALLEL_SEARCHES) as pool:
        results = list(pool.map(lambda track: check_track(slskd, track), tracks))
    print_report(results)


if __name__ == "__main__":
    main()
