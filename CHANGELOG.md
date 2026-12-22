# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- The version is shown at the bottom of every page once logged in, with a link to its release notes.

## [0.1.3] - 2026-12-22

### Added

- Downloaded files also get the album artist, the year, the MusicBrainz release ids and, when they have
  none, the album cover (from the Cover Art Archive). Jellyfin no longer has to find them on MusicBrainz,
  which is often busy. Files already downloaded are completed once, at the first start.

## [0.1.2] - 2026-12-22

### Changed

- The run page shows how far a run is: valid tracks out of the total, what Scout is doing (waiting for
  the model, checking titles, replacing rejected ones), the elapsed time, and the downloads as a last
  step with their counts. It keeps updating until the downloads are finished.

## [0.1.1] - 2026-12-22

### Added

- **Test connection** under ListenBrainz, the LLM, Jellyfin and slskd, in the setup wizard and the
  settings: it checks the address and key as typed, before saving, and says what to correct (wrong key,
  no answer, address without its `/v1` or `/api`, unknown Jellyfin user, model the server does not list).

### Changed

- "Load models" is gone: testing the LLM connection also suggests its models.
- Changing Jellyfin's address in the settings forgets its saved API key, as for the LLM and slskd: a
  saved key only goes to the server it was entered for.

### Fixed

- In the setup wizard, the models of an LLM server that needs a key could not be loaded: the key just
  typed was not sent.

## [0.1.0] - 2026-12-19

First public version.

### Added

- Weekly discovery playlist: about 40 tracks from artists you have never played and 10 unplayed
  tracks from artists you listened to in the last 90 days, published as one public ListenBrainz
  playlist that keeps the same MBID every week.
- Recommendations from any OpenAI-compatible LLM (Ollama, OpenRouter, Open WebUI…), with
  streaming so proxies such as Cloudflare do not cut long generations, and a 15-minute cap per call.
- Every suggestion is checked before publishing: ListenBrainz batch lookup first, then MusicBrainz,
  with up to 3 replacement rounds and a fallback to a popular real track.
- Local 30-day MusicBrainz cache refreshed every night, and tolerance to MusicBrainz outages.
- Learning from Jellyfin favorites and repeat listens, with an 8-week cool-down for suggested artists.
- Scheduler (Sunday 21:00 by default) with hourly retries and Apprise notifications.
- Web UI: setup wizard, history, per-week tracks with the LLM's reasons, run now, settings, optional login.
- `scout eval` command to compare models and prompts without publishing.
- Docker image `ghcr.io/v4lgrind/scout`.
- Scout downloads each week's tracks itself through your slskd (Soulseek): FLAC first, else MP3 at
  256 kbps or more, the right length and version, up to 3 files per track and 2 hours per pass. Files
  are filed as `Artist/Album/` in the discoveries folder with MusicBrainz tags, and the Jellyfin
  playlist "Scout" is replaced with them. Missing tracks are retried the next night, then with a
  **Retry** button on the week page, which shows ✔ / … / ✖ per track.
- slskd in the setup wizard (a wrong or read-only key is refused) and a **Test downloads** button in
  Settings → Library that checks slskd, both folders and the Jellyfin library.
- `downloads_done` notification: "37/50 tracks in Jellyfin".
- French web interface: `UI_LANGUAGE` (auto follows the browser, or en / fr).
- `NEW_TRACKS` and `KNOWN_TRACKS`: playlist size per category (40 and 10 by default).
- `LLM_EXTRA_BODY`: extra JSON options for every LLM request (e.g. to turn off thinking).
- With tools, the model replies DONE after its checks and writes its answer once.
- A "more artists" request when the new-artist quota is not met and nothing is left to replace.
- `LLM_TOOLS`: the model can check its candidates with two batch tools (artists on MusicBrainz,
  including whether you know them; titles in one ListenBrainz lookup) before answering.
- "Start over" in the settings and `scout reset --yes`: forget every recommendation while keeping
  settings, listening history and the playlist.
- README: recommended layout with discoveries in their own Jellyfin library.
- Housekeeping of the discoveries folder (off by default, with a trial mode): deletes downloads
  that are not favorites after 30 days and can move favorites to the main library, marking them
  favorite again in Jellyfin. "Start over" can also delete the downloaded files.

### Changed

- Explo is no longer needed: the example compose file runs Scout only, `.env` only holds folders,
  and every token is set in the setup wizard.
- Tracks Scout could not download, and weeks replaced within 6 days (a second run the same week),
  get no verdict; a replaced week's downloads stop.
- `JELLYFIN_EXPLO_PATH` is now `DISCOVERIES_PATH` (stored values are migrated); `EXPLO_FETCH_DAY`
  and `EXPLO_FETCH_TIME` are gone.
- New look: warm light and dark theme with the Nunito Sans font (served locally), orange kept for buttons, cards, pill tabs and coloured verdict pills.
- README: notifications, settings by tab, two tested model setups (DeepSeek on OpenRouter, Gemma 4 31B on llama.cpp) and new screenshots.
- When Scout picks a title itself (fallback), it skips remixes, live and other alternate versions.
- Titles match with or without their bracketed part; prompt lists have no duplicate artists.
- A playlist is published from 30 valid tracks (was 40).
- Prompt v2 (default): up to 3 artists per seed, drop an artist rather than deliberate, optional
  country, decade and album, and the 150 most played artists as a hint instead of a hard list of
  600. Each answer is capped at 8192 tokens.
- A request the model fails twice (reasoning loop, invalid output) is skipped instead of aborting
  the run.
- README: DeepSeek V4 Pro on OpenRouter is the tested setup; accuracy depends on the chosen model.
  The privacy section now says the history goes to the configured LLM.
- Default playlist description no longer says "self-hosted LLM".

[Unreleased]: https://github.com/v4lgrind/scout/compare/v0.1.3...HEAD
[0.1.3]: https://github.com/v4lgrind/scout/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/v4lgrind/scout/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/v4lgrind/scout/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/v4lgrind/scout/releases/tag/v0.1.0
