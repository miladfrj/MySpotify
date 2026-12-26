# MySpotify

MySpotify is a self-hosted playlist archive for one private Telegram forum supergroup. It creates a topic for each playlist, posts Persian track cards and optional authorized local audio, and maintains a pinned summary when the bot has permission. SQLite stores membership order, duplicate occurrences, and delivery state. Management runs in a private chat with the bot and is restricted to configured Telegram user IDs.

## Choose your Spotify source

**Spotify Free with a Development Mode app:** Start with file import and leave `SPOTIFY_SOURCE=false`. Spotify requires Premium for existing Development Mode integrations, even though its March 9 update postponed endpoint changes for existing integrations. An existing Client ID does not exempt the application from the Premium requirement. [Spotify developer access update](https://developer.spotify.com/blog/2026-02-06-update-on-developer-access-and-platform-security)

**A Client ID with sufficient access:** Enable the official Web API using PKCE. The app reads the account playlist listing and transfers the signed-in user's own playlists. Spotify's developer policy permits transfer of personal data or metadata from the user's own playlists. Followed playlists owned by another user are outside the automated transfer path. Permission errors appear in the bot's recent errors panel. [Spotify Developer Policy](https://developer.spotify.com/policy)

**Personal data export:** Request Account Data from Spotify's privacy settings. The importer accepts the ZIP directly and reads only its playlist JSON parts. An export reflects the day it was prepared. Daily runs publish imported state and newly indexed audio. Import a newer export to pick up playlist changes. Third-party metadata can also be supplied by the operator when they have permission to archive it. [Spotify account export guide](https://support.spotify.com/us/article/understanding-your-data/)

## Prepare Telegram

1. Create a bot with [BotFather](https://t.me/BotFather). Keep its token in `.env`.
2. Create or choose a **private** supergroup and enable Topics. Add the bot as an administrator with **Manage Topics** and **Pin Messages**. Keep the bot's private chat available for management.
3. Set `TELEGRAM_GROUP_ID` to the numeric supergroup ID and `TELEGRAM_ADMIN_IDS` to comma-separated numeric Telegram user IDs. To find the IDs, send the bot a private message and add it to the group, then inspect the Bot API `getUpdates` response locally before starting the archive. Look for the private message's `from.id` and the group update's `chat.id`. Keep the token and complete update payload local. [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)

## Windows 11 setup

Run these commands from the repository root in PowerShell with Python 3.12 or newer installed.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
New-Item -ItemType Directory -Force data,audio,imports
notepad .env
```

For file import, place your playlist JSON in `imports` and run the following. Choose a stable namespace for each independently refreshed export file, such as `personal-1` for `Playlist1.json`.

```powershell
.\.venv\Scripts\python.exe -m app.main import .\imports\Playlist1.json --namespace personal-1
.\.venv\Scripts\python.exe -m app.main serve
```

For a complete Spotify Account Data ZIP, pass its path to `import` in place of `Playlist1.json`. If Telegram is reachable through an existing HTTP or SOCKS proxy, set `TELEGRAM_PROXY` in the local `.env` to its URL and run `check-telegram`.

Open the bot in Telegram, send `/start`, then send `/sync`. Stop the local process with Ctrl+C before importing another export or running recovery commands.

For live Spotify access, generate an encryption key and save it in `SPOTIFY_TOKEN_KEY`. Set `SPOTIFY_CLIENT_ID` and `SPOTIFY_SOURCE=true`. Register the exact `SPOTIFY_REDIRECT_URI` in your Spotify app settings. The default is `http://127.0.0.1:8765/callback`. Run `auth` and open the printed URL in a browser on the same machine. Start `serve` after the terminal confirms that authorization was stored. PKCE uses read-only playlist scopes and requires no client secret. [Spotify PKCE flow](https://developer.spotify.com/documentation/web-api/concepts/authorization-code-pkce-flow) · [Redirect URI requirements](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri)

```powershell
.\.venv\Scripts\python.exe -m app.main key
.\.venv\Scripts\python.exe -m app.main auth
.\.venv\Scripts\python.exe -m app.main serve
```

## Linux VPS with Docker Compose

```sh
cp .env.example .env
chmod 600 .env
mkdir -p audio imports
docker compose build
```

Fill in `.env` and make files under `audio` and `imports` readable by the container's UID 10001. The containers share a named database volume and bind-mount audio and exports read-only. For file import:

```sh
docker compose run --rm archive import /archive/imports/Playlist1.json --namespace personal-1
docker compose up -d
docker compose ps
docker compose logs -f archive
```

To authorize Spotify from a VPS, register the default loopback redirect URI, generate the encryption key with `docker compose run --rm archive key`, and enter the Spotify settings in `.env`. Establish a tunnel in a terminal on your browser machine:

```sh
ssh -N -L 8765:127.0.0.1:8765 your-user@your-vps
```

In the VPS terminal, with the archive service stopped, bind the one-off callback port to the VPS loopback interface and open the printed URL on your browser machine:

```sh
docker compose run --rm -p 127.0.0.1:8765:8765 archive auth --bind 0.0.0.0
docker compose up -d
```

For later imports, run `docker compose stop archive`, repeat the import command, then `docker compose up -d`. The app takes a process lock for database-writing commands, applies Alembic migrations at startup, and uses a heartbeat file for the container health check. Retain the named volume and the encryption key when upgrading. Keep `.env`, the SQLite volume, and backups private.

## Metadata import format

Spotify's playlist export uses a top-level `playlists` list, with an `items` list under each playlist. User-supplied JSON supports this same shape, including compact catalog-style track objects:

```json
{
  "playlists": [
    {
      "id": "MyStablePlaylistId",
      "name": "Chill",
      "items": [
        {
          "track": {
            "id": "SpotifyTrackId",
            "name": "Track title",
            "artists": [{"name": "Artist name"}],
            "album": {"name": "Album name"},
            "duration_ms": 200000
          }
        }
      ]
    }
  ]
}
```

Only supply Spotify IDs when they are real catalog identifiers. Otherwise omit the track ID. For playlists without a Spotify ID, ingestion uses the playlist name as the stable key. To preserve mapping across a rename, keep a stable `id` across imports. Choose one source for each playlist to avoid separate API and file topics for the same playlist. Each file replaces the current membership of its namespace, so import independently refreshed files under distinct namespaces. Missing playlists become inactive. Some account exports lack duration or stable playlist IDs. Add verified durations in `duration_ms` if you want automatic local audio matching.

If you have a playlist cover URL, add `"artwork_url": "https://…"` or an `images` list containing a `url`. The app adds an artwork link to the topic summary when available. URLs can expire at the source. [Spotify playlist artwork documentation](https://developer.spotify.com/personal/documentation/web-api/reference/get-playlist)

## Daily archive and recovery

- `SYNC_TIMEZONE`, `SYNC_HOUR`, and `SYNC_MINUTE` set the daily time. The default is 03:00 Asia/Tehran. Daily operation requires an always-running computer or VPS. Use `/sync` after downtime if a scheduled run was missed.
- `/playlists` and `/sync_playlist` open the playlist picker. Its buttons can pause or resume a playlist. `/status` shows counts and progress. `/search` takes a track title or artist. `/retry` reruns synchronization using the delivery ledger.
- Run `python -m app.main check-telegram` with the service stopped to validate the bot, destination, and topic permissions. Run `python -m app.main audit` before and after each sync to compare persisted topic and message counts. The audit can run while the service is polling.
- Reorders and repeat occurrences update SQLite, since Telegram cannot move previously posted messages. A track gets one metadata card per playlist topic. The card records position at the time of posting. Removed memberships are counted in the summary, and Telegram posts remain as archive history. Missing or restricted entries may carry partial metadata.
- Telegram topic lookup uses stored IDs. To adopt a pre-existing topic, run `bind-topic PLAYLIST_KEY THREAD_ID` before the first publish. Use the existing topic's Telegram link to find its thread ID. The Bot API has no general forum-topic listing method. A deleted topic is recreated when Telegram reports the stored thread missing. [Telegram Bot API forum methods](https://core.telegram.org/bots/api#createforumtopic)
- Creating a topic or message can succeed remotely just before a timeout or crash. Pending creations are held for reconciliation so a blind retry cannot duplicate them. Stop the service and run `pending`. After inspecting the group, use `resolve-topic PLAYLIST_KEY THREAD_ID` or `resolve-message PLAYLIST_KEY THREAD_ID ITEM MESSAGE_ID` to attach the existing result. Use `0` for the final ID only if you confirmed the remote operation did not happen. These are `python -m app.main` subcommands on Windows or `docker compose run --rm archive` subcommands on Linux. Start the service and run `/retry` after reconciliation.
- The database is bound to the initial bot and destination. Before changing accounts or destinations, use a separate state directory and database. Remove Spotify app access through your account settings when disconnecting, and delete Spotify-derived data and group posts you no longer want retained. SQLite metadata and Telegram posts contain playlist data. The Spotify token is encrypted using the key in `.env`.

## Authorized audio and experimental adapter

Put files you may archive under `AUDIO_LIBRARY_PATH`. Open **فایل‌های صوتی** in the management menu and scan the folder, or run `scan-audio` while the service is stopped. Mutagen reads embedded title, artist and duration. Matching normalizes Persian and Arabic character variants plus English punctuation, compares title, artist and duration, and flags close matches in recent errors. Adjust `AUDIO_THRESHOLD` and `AUDIO_AMBIGUITY_MARGIN` as needed. MP3 and M4A are sent as audio. Other indexed formats such as FLAC are sent as documents. The hosted Bot API limits file uploads to 50 MB. [Telegram Bot API audio uploads](https://core.telegram.org/bots/api#sendaudio)

`MusicSourceAdapter` defines the interface for authorized sources. Telegram supports limited bot-to-bot messaging, with both bots required to enable it for direct chats. The operator's public channel identifies `@vkmusic_bot`, but no official integration API, supported automation, or forwarding authorization was found for that bot. The experimental adapter is disabled and no live requests were made. [Telegram bot-to-bot documentation](https://core.telegram.org/bots/features#bot-to-bot-communication) · [VKM public channel](https://t.me/vkmusbot_channel)

## Development checks

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
```

Automated tests mock Spotify and Telegram. End-to-end service validation requires your own credentials and private group.
