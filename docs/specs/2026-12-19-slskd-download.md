# Scout downloads the playlist through slskd (v0.1, no Explo)

Decided in the grill of 2026-12-03, approach chosen 2026-12-19.

## Goal

Setting up Scout + Explo + slskd + Jellyfin was too hard. Scout downloads the weekly playlist itself
through the user's existing slskd (Soulseek). Explo is removed. YouTube comes later.

## Behaviour

- Scout publishes the ListenBrainz playlist first (unchanged), then a **background scheduler job**
  downloads it. Each track's state is stored in a `downloads` table, so a restart resumes the pass, and
  the night pass and the Retry button reuse the same job.
- Per track: search slskd for "main artist + title" (guests and brackets dropped), keep audio files
  only, FLAC first then MP3 ≥ 256 kbps, duration within 10 s of MusicBrainz (skipped when unknown),
  title and main-artist words present in the path, and `scout.normalize.is_variant` applied to the
  file name (remix, live…) unless the requested title is itself a variant.
- Persistence (Explo's defaults): up to 3 files per track, a download stalled 15 min is cancelled,
  2 h max for the pass. A second pass the next night retries the missing tracks only. Then ✖ on the week
  page and a Retry button.
- A finished file is moved from slskd's download folder to `Discoveries/Artist/Album/`, its tags are
  rewritten from MusicBrainz (artist, title, album, MBIDs; cover kept), and the finished transfer is
  removed from slskd.
- After pass 1: Jellyfin scan, the Jellyfin playlist "Scout" is created or replaced, and one
  notification "38/50 tracks in Jellyfin". The night pass adds missing tracks silently.
- The Jellyfin library "Découvertes" is created by the user; Scout only checks that it exists.
- slskd is a documented prerequisite (not in the compose). Its URL and API key are set in Scout's
  setup wizard, with a Test button. `.env` keeps only folder paths.

## slskd API (checked in slskd 8ae1a1a, 2026-12-12)

Header `X-API-Key`. Base `/api/v0`.

- `POST /searches` `{searchText, searchTimeout (ms), ...}` → search with `id`
- `GET /searches/{id}` → `isComplete`; `GET /searches/{id}/responses` → `[{username, hasFreeUploadSlot,
  queueLength, uploadSpeed, files: [{filename, size, extension, bitRate, bitDepth, length (s), isLocked}]}]`
- `DELETE /searches/{id}`
- `POST /transfers/downloads/{username}` `[{filename, size}]`
- `GET /transfers/downloads/{username}` → directories → files with `id`, `state`, `bytesTransferred`
- `DELETE /transfers/downloads/{username}/{id}?remove=true`

Learned from the real slskd (task 0, 2026-12-19):

- slskd refuses (429) a second `POST /searches` while one is being created: create searches one at a
  time (searches themselves can run in parallel), retry on 429.
- Responses are only returned once the search is complete. Set `responseLimit` (100) so it ends early;
  if it is still running after the wait, stop it (`PUT /searches/{id}`), wait for completion, then read.
- The Soulseek server sends excluded search phrases (some major artists): those tracks get no response
  at all. They stay ✖ until YouTube exists.
- The API key may be restricted to a CIDR range (the user's is the homelab Docker network): Scout must
  run inside it, or the range must include Scout's address.
- `POST /transfers/downloads/{username}` answers `{enqueued, failed}` (a 201 can still list failures),
  is marked obsolete in favour of batches, and also answers 429 when busy. Usernames go in the path
  percent-encoded. The key must be read-write (the default role is read-only): the Test button checks it.
- Where slskd puts a finished file depends on its own destination settings and is not in the API:
  find it in slskd's download folder by file name and size.
- Result on the 47-track test playlist: 45/47 found (95 %), 43 FLAC. Gate passed.

## Tasks

0. Standalone stdlib script: search the current playlist in slskd, report the hit rate. Run by the
   user on the server. **Gate**: ≥ 80 % found → go on; below → discuss.
1. slskd client (httpx): search, enqueue, transfer state, remove.
2. File picker (pure function).
3. `downloads` table and its states.
4. Downloader job: candidates, monitoring, move, MusicBrainz tags (`mutagen`).
5. Wiring: after publish, night pass, Jellyfin scan + "Scout" playlist, notification.
6. Remove Explo traces from learning (`explo_fetch_day/time`, `last_explo_fetch`).
7. Settings and wizard: slskd Test, Jellyfin library check, locales.
8. Week page: ✔ / … / ✖ per track, Retry button.
9. Compose (Scout only), minimal `.env`, README, CHANGELOG, screenshots.
10. User: deploy, one real weekly cycle, tag v0.1.0.

## Not verified here

No Soulseek account on the dev VM: tasks 1-5 are tested against a fake slskd; the real test is on the
user's server.
