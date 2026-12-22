from typing import Any, Protocol

import httpx

from scout.models import LibTrack
from scout.normalize import norm_name, norm_title, same_title

_PAGE_SIZE = 1000
_MBID_KEY = "MusicBrainzRecording"


class LibraryUnavailable(Exception):
    pass


class JellyfinUserNotFound(LibraryUnavailable):
    pass


class LibrarySource(Protocol):
    discoveries_path: str

    def tracks(self) -> list[LibTrack]: ...


def _to_track(item: dict[str, Any]) -> LibTrack:
    artists = tuple(item.get("Artists") or ())
    if not artists and item.get("AlbumArtist"):
        artists = (item["AlbumArtist"],)
    return LibTrack(
        title=item.get("Name", ""),
        artists=artists,
        path=item.get("Path", ""),
        recording_mbid=(item.get("ProviderIds") or {}).get(_MBID_KEY) or None,
        favorite=bool((item.get("UserData") or {}).get("IsFavorite", False)),
        item_id=item.get("Id", ""),
    )


class JellyfinLibrary:
    def __init__(
        self,
        http: httpx.Client,
        url: str,
        api_key: str,
        user_name: str,
        discoveries_path: str,
    ) -> None:
        self._http = http
        self._base = url.rstrip("/")
        self._headers = {"Authorization": f'MediaBrowser Token="{api_key}"'}
        self._user_name = user_name
        self.discoveries_path = discoveries_path

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        try:
            resp = self._http.get(self._base + path, params=params, headers=self._headers)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise LibraryUnavailable(f"Jellyfin request failed: {exc}") from exc

    def _post(self, path: str) -> None:
        try:
            self._http.post(self._base + path, headers=self._headers).raise_for_status()
        except httpx.HTTPError as exc:
            raise LibraryUnavailable(f"Jellyfin request failed: {exc}") from exc

    def replace_playlist(self, name: str, item_ids: list[str]) -> str:
        """Delete the user's playlists called ``name`` and create it again with these tracks."""
        user_id = self._user_id()
        found = self._get(f"/Users/{user_id}/Items", {"IncludeItemTypes": "Playlist", "Recursive": "true"})
        try:
            # Created first: if Jellyfin fails, the user keeps last week's playlist.
            resp = self._http.post(
                self._base + "/Playlists",
                # Jellyfin makes playlists public by default: this one is only for its user.
                json={"Name": name, "Ids": item_ids, "UserId": user_id, "MediaType": "Audio", "IsPublic": False},
                headers=self._headers,
            )
            resp.raise_for_status()
            new_id = str(resp.json()["Id"])
            for playlist in found.get("Items") or []:
                if playlist.get("Name", "").casefold() == name.casefold() and playlist.get("Id") != new_id:
                    self._http.delete(f"{self._base}/Items/{playlist['Id']}", headers=self._headers).raise_for_status()
            return new_id
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise LibraryUnavailable(f"Jellyfin playlist update failed: {exc}") from exc

    def virtual_folders(self) -> list[dict[str, Any]]:
        """Jellyfin's libraries, each with its folder ``Locations``."""
        found = self._get("/Library/VirtualFolders")
        return found if isinstance(found, list) else []

    def refresh(self) -> None:
        """Ask Jellyfin to scan its libraries (it returns at once and scans in the background)."""
        self._post("/Library/Refresh")

    def set_favorite(self, item_id: str) -> None:
        self._post(f"/Users/{self._user_id()}/FavoriteItems/{item_id}")

    def _user_id(self) -> str:
        wanted = self._user_name.casefold()
        for user in self._get("/Users"):
            if user.get("Name", "").casefold() == wanted:
                return user["Id"]
        raise JellyfinUserNotFound("Jellyfin user not found")

    def check_user(self) -> None:
        """Raise LibraryUnavailable if Jellyfin does not answer, refuses the key or has no such user."""
        self._user_id()

    def tracks(self) -> list[LibTrack]:
        user_id = self._user_id()
        out: list[LibTrack] = []
        start = 0
        while True:
            data = self._get(
                f"/Users/{user_id}/Items",
                {
                    "IncludeItemTypes": "Audio",
                    "Recursive": "true",
                    "Fields": "Path,ProviderIds",
                    "EnableUserData": "true",
                    "StartIndex": start,
                    "Limit": _PAGE_SIZE,
                },
            )
            items = data.get("Items") or []
            out.extend(_to_track(i) for i in items)
            start += _PAGE_SIZE
            if not items or start >= data.get("TotalRecordCount", 0):
                return out


def track_matches(
    lib: LibTrack, artist_name: str, title: str, recording_mbid: str | None
) -> bool:
    if lib.recording_mbid and recording_mbid and lib.recording_mbid == recording_mbid:
        return True
    wanted_title = norm_title(title)
    if not wanted_title or not same_title(lib.title, title):
        return False
    wanted = norm_name(artist_name)
    return wanted != "" and any(norm_name(a) == wanted for a in lib.artists)


def in_discoveries(lib: LibTrack, discoveries_path: str) -> bool:
    """Whether the track is inside the discoveries folder (a whole folder, not a name prefix)."""
    folder = discoveries_path.rstrip("/") + "/"
    return lib.path.startswith(folder)
