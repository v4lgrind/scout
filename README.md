# Scout

A self-hosted service that gives you a fresh weekly discovery playlist without relying on ListenBrainz's recommendation engine. It reads your listening history from ListenBrainz, asks an LLM for discoveries, checks that every suggestion exists on MusicBrainz, and publishes a public ListenBrainz playlist that [Explo](https://github.com/LumePart/Explo) can import into Jellyfin.

## What it does / Why

ListenBrainz no longer reliably produces its weekly "Created for you" playlists (Weekly Exploration, Weekly Jams). This tool replaces that engine: every week it proposes about 40 new-artist tracks plus 10 tracks from artists you already know, and learns from what you actually keep.

## How it works

```
ListenBrainz history --> LLM (any OpenAI-compatible API)
                              |
                              v
                  MusicBrainz check (does it exist?)
                              |
                              v
        public ListenBrainz playlist (same MBID, replaced weekly)
                              |
                              v
              Explo imports it --> Jellyfin library
```

The run happens on Sunday at 21:00 (Europe/Paris by default). A playlist needs at least 60 % of its tracks (30 of the default 50) to be published. If a step fails, it retries hourly, up to 6 times, then keeps last week's playlist and sends a notification.

## Screenshots

**History**: each weekly playlist with its success rate, the recent runs, and a button to run now.

![History page](docs/screenshots/history.png)

**Weekly playlist**: every track with the reason the LLM gave, the artist it started from, and whether you kept it.

![Weekly playlist page](docs/screenshots/week.png)

**First-time setup**: password, ListenBrainz account and LLM server; Jellyfin and notifications are optional.

![Setup wizard](docs/screenshots/setup.png)

**Settings**: everything can be changed later; secrets are never shown back.

![Settings page](docs/screenshots/settings.png)

## Requirements

- A music server (Jellyfin, Navidrome, Plex…) that sends what you play to ListenBrainz: Scout learns your taste from that history. With Jellyfin, install the ListenBrainz plugin (Dashboard → Plugins → Catalog) and enter your ListenBrainz token in it.
- A ListenBrainz account and [user token](https://listenbrainz.org/settings/).
- An OpenAI-compatible LLM API, cloud or local (see [Choosing a model](#choosing-a-model)).
- Optional: Jellyfin (favorites as a like signal, housekeeping), Apprise URLs for notifications.
- [Explo](https://github.com/LumePart/Explo), to download the tracks into your library. It is included in the example compose file. Without it the playlist still works on ListenBrainz, but Scout cannot tell which tracks reached your library, so it learns only from re-listens.

## Install

The example compose file starts Scout and Explo together (Explo downloads from YouTube; slskd and Ollama are optional blocks), with one `.env` file for both.

1. Get the two files and create the folders (create them yourself so Scout and Explo, both uid 1000, can write in them):

   ```sh
   cp docker-compose.example.yml docker-compose.yml
   cp .env.example .env
   mkdir -p data explo discoveries
   ```

2. Fill `.env`: ListenBrainz, LLM (or leave it empty and use Scout's setup page) and Jellyfin.
3. In Jellyfin, mount the discoveries folder at `DISCOVERIES_PATH` (for example `- /path/to/discoveries:/discoveries` in Jellyfin's compose file) and add it as a new music library named like `JELLYFIN_DISCOVERIES_LIBRARY`. See [Recommended layout](#recommended-layout).
4. Start everything:

   ```sh
   docker compose up -d
   ```

Scout listens on port 8080 and keeps its SQLite database in `./data`; Explo's web UI is on port 7288. Values set in `.env` show as locked in Scout's settings; change them in `.env` and run `docker compose up -d` again.

Explo's web UI has no password by default: set `UI_USERNAME` and `UI_PASSWORD` in its `environment` if other people can reach port 7288.

Scout alone: keep only the `scout` service. Its container starts as root only to create `/data` and give it to the `app` user (uid 1000), then drops privileges; to run as another user from the start, set `user: "1000:1000"` (or your own uid:gid), and make the data folder writable by that user.

## First run

1. Open `http://<host>:8080`. You are redirected to the setup wizard: set a password, then complete what `.env` did not set (LLM, optionally Jellyfin and Apprise).
2. Click **Run now** to generate the first playlist (5 to 20 minutes). The public playlist is created on the first run.
3. Copy the playlist URL shown in the page header.

## Explo import

1. Open Explo's web interface (port 7288). Its setup wizard is already filled from `.env`: confirm it. Then import a custom playlist by pasting the playlist URL.
2. Set auto-refresh to **7 days**. The playlist keeps the same MBID and its content is replaced each week, so Explo follows it automatically.
3. Explo refreshes at 04:00 and its download job is a separate cron that reads the cache. Make the download for this playlist run **after** the 04:00 refresh (for example 05:00), otherwise it downloads last week's content.

## Recommended layout

Keep discoveries out of your main music library, so they do not mix with your albums and can be wiped in one go:

1. Point Explo's downloads at a folder of their own, outside your music library, for example `/srv/discoveries` (not `/srv/music/discoveries`).
2. In Jellyfin, add it as a separate music library, for example "Discoveries", and set Explo's `LIBRARY_NAME` to that library.
3. Set `JELLYFIN_EXPLO_PATH` to that folder **as Jellyfin sees it** (its path inside the Jellyfin container), for example `/discoveries/`.
4. Mount that folder in Scout too, **at the same path as in Jellyfin**, if you want Scout's housekeeping (below).

Do not move your existing music to reorganise it: Jellyfin treats moved files as new items and loses their play counts and favorites.

## Housekeeping

Scout can keep the discoveries folder tidy every night (04:30 by default, after Explo's download):

- files that are not Jellyfin favorites are deleted once they are older than 30 days (`HOUSEKEEPING_DAYS`);
- favorites are moved to `KEEP_DESTINATION` (for example your main library, as `Artist/Album/file`) and marked favorite again in Jellyfin, since Jellyfin gives moved files a new id. Leave it empty to keep favorites where they are; they are then never deleted.

It is off by default. Set **Housekeeping** to *Trial* first: Scout then only lists what it would move and delete (Settings → Housekeeping → Check now). Switch to *On* once the list looks right.

Requirements:

- the discoveries folder (and `KEEP_DESTINATION`, if set) is mounted in Scout at the **same path** as in Jellyfin;
- Scout runs as uid 1000: it must be allowed to write in those folders (for example run Explo with the same uid, or `chown` the folder);
- Jellyfin must be configured: without the list of favorites, Scout never deletes anything.

## Starting over

To forget every recommendation (past weeks, verdicts, excluded artists, used seeds), use **Settings → Start over** or:

```sh
docker compose exec scout scout reset --yes
```

Settings, listening history and the playlist address are kept, so Explo keeps following the same playlist. In the web UI you can also tick **Also delete the downloaded files that are not favorites**; otherwise empty the discoveries folder yourself, then rescan the Jellyfin library.

## Configuration

Settings can be set in the web UI or with environment variables. Environment variables override the UI (the field is shown locked). Secrets are never shown back in the UI or logs. Apprise tags go in the URL itself (see the Apprise documentation).

| Environment variable | Default | Description |
|---|---|---|
| `LISTENBRAINZ_USER` | - | ListenBrainz username (required). |
| `LISTENBRAINZ_TOKEN` | - | ListenBrainz user token, used to write the playlist (required). **Secret.** |
| `LLM_BASE_URL` | `http://ollama:11434/v1` | OpenAI-compatible API base URL (required). |
| `LLM_API_KEY` | - | API key for the LLM server, if it needs one. **Secret.** |
| `LLM_MODEL` | - | Model name to ask for (required). |
| `LLM_TEMPERATURE` | `0.5` | Sampling temperature. |
| `LLM_STREAM` | `true` | Stream LLM responses. Keeps reverse proxies such as Cloudflare (100 s limit) from cutting long generations; set `false` if your server does not support streaming. |
| `LLM_TOOLS` | `false` | Let the model check its candidates before answering (function calling): one batch call checks whether artists exist on MusicBrainz and whether you already know them, another checks titles. The server must support tools. |
| `LLM_EXTRA_BODY` | - | JSON object added to every LLM request, for server-specific options. For example `{"chat_template_kwargs": {"enable_thinking": false}}` turns off the thinking of models such as Gemma or Qwen on llama.cpp, which makes them about 4 times faster here. |
| `JELLYFIN_URL` | - | Jellyfin base URL (optional; enables favorites as a like signal). |
| `JELLYFIN_API_KEY` | - | Jellyfin API key. **Secret.** |
| `JELLYFIN_USER` | - | Jellyfin user whose favorites are read. |
| `JELLYFIN_EXPLO_PATH` | `/music/explo/` | Discoveries folder where Explo downloads land, as Jellyfin sees it (see [Recommended layout](#recommended-layout)). |
| `HOUSEKEEPING_MODE` | `off` | `off`, `dry_run` (only list what would change) or `on`. See [Housekeeping](#housekeeping). |
| `HOUSEKEEPING_DAYS` | `30` | Delete downloads that are not favorites after this many days. |
| `KEEP_DESTINATION` | - | Folder favorites are moved to (same path in Scout and Jellyfin). Empty keeps them in place. |
| `HOUSEKEEPING_TIME` | `04:30` | Time of the nightly housekeeping (HH:MM). |
| `SCHEDULE_DAY` | `sun` | Weekday of the weekly run. |
| `SCHEDULE_TIME` | `21:00` | Time of the weekly run (HH:MM). |
| `PREFETCH_TIME` | `03:30` | Time of the nightly MusicBrainz cache refresh (HH:MM). |
| `TZ` | `Europe/Paris` | Time zone for the schedule. |
| `RETRY_COUNT` | `6` | Maximum retries after a failed run. |
| `RETRY_INTERVAL_MINUTES` | `60` | Minutes between retries. |
| `EXPLO_FETCH_DAY` | `mon` | Weekday of Explo's refresh job; tracks not yet fetched by then count as replaceable. |
| `EXPLO_FETCH_TIME` | `04:00` | Time of Explo's refresh job (HH:MM). |
| `NEW_TRACKS` | `40` | Tracks from new artists per playlist (0 to 100). |
| `KNOWN_TRACKS` | `10` | Unplayed tracks from artists you know (0 to 50). A playlist is published from 60 % of the total. |
| `PLAYLIST_TITLE` | `Weekly Discovery` | Title of the public playlist. |
| `PLAYLIST_DESCRIPTION` | `Weekly discovery playlist generated by Scout.` | Description of the public playlist. |
| `NOTIFY_URLS` | - | Apprise URL(s). Put Apprise tags in the URL itself. **Secret.** |
| `NOTIFY_ON_SUCCESS` | `false` | Also notify on success, with the weekly summary. |
| `AUTH_DISABLED` | `false` | Disable the web login (only behind a trusted reverse proxy). |
| `AUTH_USERNAME` | `admin` | Web UI username. |
| `AUTH_PASSWORD` | - | Web UI password. Environment only, cannot be set from the UI. **Secret.** |

## Choosing a model

The tested setup is **DeepSeek V4 Pro on [OpenRouter](https://openrouter.ai)** (`LLM_BASE_URL=https://openrouter.ai/api/v1`, `LLM_MODEL=deepseek/deepseek-v4-pro`): a weekly run takes 5 to 20 minutes and about 35 to 50 % of its suggestions pass validation, the rest being replaced automatically.

Any OpenAI-compatible server works, local (Ollama, llama.cpp…) or cloud. How accurate the suggestions are depends on the model you choose: every title is checked, and invented tracks are replaced or dropped.

Thinking models that hesitate about an artist can loop in their reasoning. Scout skips a request the model fails twice, and with `LLM_TOOLS=true` the model can check its candidates instead of guessing.

Compare candidates on your own history with the eval command, which generates a playlist without publishing it and prints quality rates (valid rate, rejections, fallbacks). Results vary from run to run because seed artists are drawn at random: compare at least 3 runs per model.

```sh
scout eval --model <name>
docker compose exec scout scout eval --model <name>
```

`--prompts DIR` evaluates a modified prompt template directory.

## How learning works

- Every proposed track is recorded. Likes come from Jellyfin favorites, matched by recording MBID or normalized artist and title (never by Jellyfin id, which changes when files move). Re-listens in ListenBrainz are the other signal.
- Verdict after 30 days. New-artist track: success with a favorite or at least 3 listens of the artist; otherwise the artist is excluded for 8 weeks. Known-artist track: success with a favorite or at least 2 listens of the track; otherwise only that track is excluded.
- Tracks that were never available (replaced before Explo ran, or never found in the Explo folder) get no verdict.
- Successes become positive examples in later prompts.

## Privacy

- The public playlist contains only tracks, the title and the description. LLM reasons and statistics stay local.
- The MusicBrainz User-Agent is `scout/<version> ( <repo url> )` and contains no personal data.
- Your listening history (top artists and played titles) is sent to the LLM you configure: it stays on your network with a local server, and goes to the provider with a cloud API such as OpenRouter.

## Development

```sh
uv sync
uv run pytest
```

## License

MIT
