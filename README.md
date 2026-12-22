# Scout

A self-hosted service that gives you a fresh weekly discovery playlist without relying on ListenBrainz's recommendation engine. It reads your listening history from ListenBrainz, asks an LLM for discoveries, checks that every suggestion exists on MusicBrainz, and publishes a public ListenBrainz playlist, then downloads the tracks through your [slskd](https://github.com/slskd/slskd) (Soulseek) into a Jellyfin playlist.

## What it does / Why

ListenBrainz no longer reliably produces its weekly "Created for you" playlists (Weekly Exploration, Weekly Jams). This tool replaces that engine: every week it proposes tracks from artists you have never played (40 by default) and unplayed tracks from artists you know (10 by default), and learns from what you actually keep.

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
   slskd downloads it --> Jellyfin playlist "Scout"
```

Once the playlist is published, Scout searches each track on Soulseek (FLAC first, else MP3 at 256 kbps or more, with the right length and no remix or live version unless asked), downloads it, files it as `Artist/Album/` in the discoveries folder with MusicBrainz tags and the album cover, and fills the Jellyfin playlist "Scout". It tries up to 3 files per track and gives up on a pass after 2 hours; the next night it retries the missing tracks once, and the week page has a **Retry** button.

The run happens on Sunday at 21:00 (Europe/Paris by default). A playlist needs at least 60 % of its tracks (30 of the default 50) to be published. If a step fails, it retries hourly, up to 6 times, then keeps last week's playlist and sends a notification.

## Screenshots

A warm, plain interface in English or French, light or dark following your system.

**History**: each weekly playlist with its success rate, when the next one comes, and a button to run now. Evaluation runs are hidden behind a link.

![History page](docs/screenshots/history.png)

**Weekly playlist**: new artists and artists you know, each track with the reason the LLM gave, the artist it started from, its verdict and its download (✔ downloaded, … queued or downloading, ✖ not found, with a button to retry the missing ones). Titles Scout picked itself are marked.

![Weekly playlist page](docs/screenshots/week.png)

![Weekly playlist page, dark theme](docs/screenshots/week-dark.png)

**First-time setup**: password, ListenBrainz account and LLM server, then Jellyfin, slskd and notifications.

![Setup wizard](docs/screenshots/setup.png)

**Settings**: five tabs (General, LLM, Library, Notifications, Maintenance); the Library tab holds Jellyfin, slskd, housekeeping and the **Test downloads** button. Tokens and keys are never shown back; notification URLs only show their scheme and host. The interface is in English or French.

![Settings, General tab](docs/screenshots/settings.png)

![Settings, LLM tab](docs/screenshots/settings-llm.png)

![Settings, Library tab](docs/screenshots/settings-library.png)

![Settings, Notifications tab](docs/screenshots/settings-notifications.png)

## Requirements

- A music server (Jellyfin, Navidrome, Plex…) that sends what you play to ListenBrainz: Scout learns your taste from that history. With Jellyfin, install the ListenBrainz plugin (Dashboard → Plugins → Catalog) and enter your ListenBrainz token in it.
- A ListenBrainz account and [user token](https://listenbrainz.org/settings/).
- An OpenAI-compatible LLM API, cloud or local (see [Choosing a model](#choosing-a-model)).
- [slskd](https://github.com/slskd/slskd) 0.26 or newer, already running and logged in to Soulseek, with an API key that has the **read-write** role (Scout searches and downloads with it). If the key is limited to some networks (CIDR), include the one Scout connects from. Soulseek expects you to share some music.
- Jellyfin, with a music library on the discoveries folder (see [Recommended layout](#recommended-layout)). Without Jellyfin, the tracks are still downloaded but there is no Jellyfin playlist, no favorites signal and no housekeeping.
- Optional: a webhook or another service for notifications.

## Install

1. Get the two files and create the folders (create them yourself so Scout, uid 1000, can write in them):

   ```sh
   cp docker-compose.example.yml docker-compose.yml
   cp .env.example .env
   mkdir -p data discoveries
   ```

2. Fill `.env`: only folders. To reach slskd and Jellyfin by container name (`http://slskd:5030`), put Scout on their Docker network (commented block in the compose file); otherwise use the host's address. `SLSKD_DOWNLOADS_DIR` is the folder where slskd saves finished downloads; Scout must be allowed to write in it, since it moves the files out (run slskd as uid 1000, or `chown` the folder).
3. In Jellyfin, mount the discoveries folder at `DISCOVERIES_PATH` (for example `- /path/to/discoveries:/discoveries` in Jellyfin's compose file) and add a music library on it. See [Recommended layout](#recommended-layout).
4. Start Scout:

   ```sh
   docker compose up -d
   ```

Scout listens on port 8080 and keeps its SQLite database in `./data`. Values set in the compose file show as locked in Scout's settings; change them there and run `docker compose up -d` again.

Scout's container starts as root only to create `/data` and give it to the `app` user (uid 1000), then drops privileges; to run as another user from the start, set `user: "1000:1000"` (or your own uid:gid), and make the folders writable by that user.

## First run

1. Open `http://<host>:8080`. You are redirected to the setup wizard: set a password, then ListenBrainz, the LLM, Jellyfin, slskd and notifications. **Test connection**, under each service, checks the address and the key you just typed before you save, and says which one is wrong; for the LLM it also suggests the server's models. The same buttons are in the settings.
2. In **Settings → Library**, click **Test downloads**: it checks slskd, both folders and the Jellyfin library.
3. Click **Run now** to generate the first playlist (about 10 to 30 minutes, depending on the model). The downloads then start in the background; follow them on the week page (✔ downloaded, … downloading, ✖ not found).

## Recommended layout

Keep discoveries out of your main music library, so they do not mix with your albums and can be wiped in one go:

1. Use a folder of its own for discoveries, outside your music library, for example `/srv/discoveries` (not `/srv/music/discoveries`).
2. In Jellyfin, add it as a separate music library, for example "Discoveries".
3. Set `DISCOVERIES_PATH` to that folder **as Jellyfin sees it** (its path inside the Jellyfin container), for example `/discoveries/`, and mount it in Scout **at the same path**.

Do not move your existing music to reorganise it: Jellyfin treats moved files as new items and loses their play counts and favorites.

## Housekeeping

Scout can keep the discoveries folder tidy every night (04:30 by default):

- files that are not Jellyfin favorites are deleted once they are older than 30 days (`HOUSEKEEPING_DAYS`);
- favorites are moved to `KEEP_DESTINATION` (for example your main library, as `Artist/Album/file`) and marked favorite again in Jellyfin, since Jellyfin gives moved files a new id. Leave it empty to keep favorites where they are; they are then never deleted.

It is off by default. Set **Housekeeping** to *Trial* first: Scout then only lists what it would move and delete (Settings → Library → Check now). Switch to *On* once the list looks right.

Requirements:

- the discoveries folder (and `KEEP_DESTINATION`, if set) is mounted in Scout at the **same path** as in Jellyfin;
- Scout runs as uid 1000: it must be allowed to write in those folders (`chown` them if needed);
- Jellyfin must be configured: without the list of favorites, Scout never deletes anything.

## Starting over

To forget every recommendation (past weeks, verdicts, excluded artists, used seeds), use **Settings → Maintenance → Start over** or:

```sh
docker compose exec scout scout reset --yes
```

Settings, listening history and the playlist address are kept. Start over is refused while a download pass runs. In the web UI you can also tick **Also delete the downloaded files that are not favorites**; otherwise empty the discoveries folder yourself, then rescan the Jellyfin library.

## Notifications

Scout can tell you when a run fails, when the ListenBrainz playlist had to be recreated and, if you want, when each week's tracks are in Jellyfin ("37/50 tracks in Jellyfin"). Set it up in **Settings → Notifications**: fill in one destination, the other or both; every notification goes to all of them.

- **Webhook** (`WEBHOOK_URL`): Scout sends a JSON `POST` you can plug into n8n, Home Assistant, a chat bot…

  ```json
  {"event": "playlist_published", "title": "Discovery playlist ready",
   "message": "50 tracks published: https://listenbrainz.org/playlist/…",
   "playlist_url": "https://listenbrainz.org/playlist/…", "tracks": 50, "week": "2026-W49"}
  ```

  `event` is one of `playlist_published` (without slskd), `downloads_done` (after the first download pass), `playlist_recreated`, `run_failed`, `housekeeping_error`, or `test` for the **Send a test notification** button of the Notifications tab.
- **Other services** (`NOTIFY_URLS`): ntfy, Discord, Gotify, Telegram, e-mail and about 100 more, written as URLs such as `ntfy://topic` or `discord://webhook_id/token`. The formats are those of [Apprise](https://github.com/caronc/apprise/wiki); separate several URLs with spaces.

**Send a test notification** (Notifications tab) uses the saved settings and tells you which destinations got it ("Notification sent to: webhook (n8n.example.com), ntfy"). Once saved, the URLs show only their scheme and host, such as `ntfy://•••`: leave them as they are to keep them, empty a field to remove it, or type a whole new URL to replace it.

## Configuration

Settings can be set in the web UI (Settings, in five tabs) or with environment variables. Environment variables override the UI (the field is shown locked). Secrets are never shown back in the UI or written to the logs; notification URLs only show their scheme and host.

**General**

| Environment variable | Default | Description |
|---|---|---|
| `LISTENBRAINZ_USER` | - | ListenBrainz username (required). |
| `LISTENBRAINZ_TOKEN` | - | ListenBrainz user token, used to write the playlist (required). **Secret.** |
| `PLAYLIST_TITLE` | `Weekly Discovery` | Title of the public playlist. |
| `PLAYLIST_DESCRIPTION` | `Weekly discovery playlist generated by Scout.` | Description of the public playlist. |
| `NEW_TRACKS` | `40` | Tracks from new artists per playlist (0 to 100). |
| `KNOWN_TRACKS` | `10` | Unplayed tracks from artists you know (0 to 50). A playlist is published from 60 % of the total. |
| `SCHEDULE_DAY` | `sun` | Weekday of the weekly run. |
| `SCHEDULE_TIME` | `21:00` | Time of the weekly run (HH:MM). |
| `TZ` | `Europe/Paris` | Time zone for the schedule. |
| `AUTH_DISABLED` | `false` | Disable the web login (only behind a trusted reverse proxy). |
| `AUTH_USERNAME` | `admin` | Web UI username. |
| `AUTH_PASSWORD` | - | Web UI password. Environment only, cannot be set from the UI. **Secret.** |
| `UI_LANGUAGE` | `auto` | `auto` (browser language), `en` or `fr`. |

**LLM**

| Environment variable | Default | Description |
|---|---|---|
| `LLM_BASE_URL` | `http://ollama:11434/v1` | OpenAI-compatible API base URL (required). |
| `LLM_API_KEY` | - | API key for the LLM server, if it needs one. **Secret.** |
| `LLM_MODEL` | - | Model name to ask for (required). |
| `LLM_TOOLS` | `false` | Let the model check its candidates before answering (function calling): one batch call checks whether artists exist on MusicBrainz and whether you already know them, another checks titles. The server must support tools. |
| `LLM_TEMPERATURE` | `0.5` | Sampling temperature. |
| `LLM_STREAM` | `true` | Stream LLM responses. Keeps reverse proxies such as Cloudflare (100 s limit) from cutting long generations; set `false` if your server does not support streaming. |
| `LLM_EXTRA_BODY` | - | JSON object added to every LLM request, for server-specific options. For example `{"chat_template_kwargs": {"enable_thinking": false}}` turns off the thinking of models such as Gemma or Qwen on llama.cpp. |

**Library**

| Environment variable | Default | Description |
|---|---|---|
| `JELLYFIN_URL` | - | Jellyfin base URL (optional; enables favorites as a like signal). |
| `JELLYFIN_API_KEY` | - | Jellyfin API key. **Secret.** |
| `JELLYFIN_USER` | - | Jellyfin user whose favorites are read. |
| `DISCOVERIES_PATH` | `/discoveries/` | Discoveries folder where Scout files its downloads, at the same path in Jellyfin and in Scout (see [Recommended layout](#recommended-layout)). |
| `SLSKD_URL` | - | URL of your slskd, for example `http://slskd:5030`. |
| `SLSKD_API_KEY` | - | slskd API key with the read-write role. **Secret.** |
| `SLSKD_DOWNLOADS_PATH` | `/slskd-downloads/` | slskd's downloads folder, as mounted in Scout. |
| `HOUSEKEEPING_MODE` | `off` | `off`, `dry_run` (only list what would change) or `on`. See [Housekeeping](#housekeeping). |
| `HOUSEKEEPING_DAYS` | `30` | Delete downloads that are not favorites after this many days. |
| `KEEP_DESTINATION` | - | Folder favorites are moved to (same path in Scout and Jellyfin). Empty keeps them in place. |
| `HOUSEKEEPING_TIME` | `04:30` | Time of the nightly housekeeping (HH:MM). |

**Notifications**

| Environment variable | Default | Description |
|---|---|---|
| `WEBHOOK_URL` | - | URL that receives a JSON `POST` for each notification (see [Notifications](#notifications)). **Secret.** |
| `NOTIFY_URLS` | - | Other services (ntfy, Discord, Gotify…), as Apprise URLs separated by spaces. **Secret.** |
| `NOTIFY_ON_SUCCESS` | `false` | Also notify when a playlist is published (with slskd: once its first download pass is over). |

**Maintenance**

| Environment variable | Default | Description |
|---|---|---|
| `PREFETCH_TIME` | `03:30` | Time of the nightly MusicBrainz cache refresh and of the download pass that retries missing tracks (HH:MM). |
| `RETRY_COUNT` | `6` | Maximum retries after a failed run. |
| `RETRY_INTERVAL_MINUTES` | `60` | Minutes between retries. |

## Choosing a model

Any OpenAI-compatible server works, local (Ollama, llama.cpp…) or cloud. How accurate the suggestions are depends on the model you choose: every title is checked, and invented tracks are replaced or dropped. Two setups are tested:

| Setup | Settings | Result on one real history |
|---|---|---|
| **Cloud: DeepSeek V4 Pro on [OpenRouter](https://openrouter.ai)** | `LLM_BASE_URL=https://openrouter.ai/api/v1`, `LLM_MODEL=deepseek/deepseek-v4-pro` | 50 tracks in 20 to 30 min, about 40 % of the suggestions kept (measured with the first prompt version, without tools) |
| **Local: Gemma 4 31B on llama.cpp** | `LLM_TOOLS=true`, `LLM_EXTRA_BODY={"chat_template_kwargs": {"enable_thinking": false}}` | 50 tracks in 13 min, 55 % kept, no invented or already known artist |

On the same server, Qwen 3.8 27B and Inkling 2 mini also finished with tools, but Scout had to pick most of their titles itself (36 and 28 of 50), and Inkling ignored the option that turns thinking off.

Tips for local models:

- **Turn thinking off** with `LLM_EXTRA_BODY` if the model supports it: the task is recall, not reasoning. It made Gemma 4 times faster with the same precision, and thinking models that hesitate about an artist can loop in their reasoning.
- **Turn tools on** (`LLM_TOOLS=true`) if the server supports function calling: the model checks its candidates in batches instead of guessing, so almost nothing is rejected.
- A request the model fails twice is skipped; the run goes on with the others.

Compare candidates on your own history with the eval command, which generates a playlist without publishing it and prints quality rates (valid rate, rejections, fallbacks, tool calls). Results vary from run to run because seed artists are drawn at random: compare several runs per model.

```sh
scout eval --model <name>
docker compose exec scout scout eval --model <name>
```

`--prompts DIR` evaluates a modified prompt template directory.

## How learning works

- Every proposed track is recorded. Likes come from Jellyfin favorites, matched by recording MBID or normalized artist and title (never by Jellyfin id, which changes when files move). Re-listens in ListenBrainz are the other signal.
- Verdict after 30 days. New-artist track: success with a favorite or at least 3 listens of the artist; otherwise the artist is excluded for 8 weeks. Known-artist track: success with a favorite or at least 2 listens of the track; otherwise only that track is excluded.
- Tracks that were never available (not found on Soulseek, or replaced by the next week before they were downloaded) get no verdict.
- Successes become positive examples in later prompts.

## Privacy

- The public playlist contains only tracks, the title and the description. LLM reasons and statistics stay local.
- Album covers come from the [Cover Art Archive](https://coverartarchive.org), which sees which album is asked for.
- The MusicBrainz User-Agent is `scout/<version> ( <repo url> )` and contains no personal data.
- Your listening history (top artists and played titles) is sent to the LLM you configure: it stays on your network with a local server, and goes to the provider with a cloud API such as OpenRouter.

## Development

```sh
uv sync
uv run pytest
```

## License

MIT. The interface uses the Nunito Sans font, under the SIL Open Font License 1.1 (`src/scout/web/static/fonts/NunitoSans-OFL.txt`).
