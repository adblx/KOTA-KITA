# KOTA-KITA

## Deploy KOTA KITA bots on one Wispbyte application

Use Python 3.11 and upload the contents of `kota-kita-discord-runtime.zip` to the Discord bot application directory. Install dependencies with:

```bash
pip install -r requirements.txt
```

Set the Wispbyte startup command to:

```bash
python main.py
```

The runtime package intentionally excludes `.env`, `data/`, legacy state files, tests, and the old `Bot.zip`. Keep the existing private `.env`, production `data/` directory, and `json/violations.json` / `json/pending_punishments.json` files intact when updating code; Polisi may need the JSON files as one-time migration sources if its SQLite store has not been initialized. The bot also supports old root-level JSON paths during deployment transition. Do not replace `.env` with `env.example`; use `env.example` only as a reference for variable names. Replace previously committed credentials with newly rotated values before startup. Back up production databases before any manual file replacement.

## KOTA KITA Control Center API

The Android Control Center connects to this API; user accounts and passwords are stored only on the server, in `data/control_center.sqlite3`. The APK stores the backend URL and keeps the active login token in memory only.

- Keep the Wispbyte startup command as `python main.py`; the API starts alongside the bot supervisors.
- The API listens on Wispbyte's `PORT` when supplied, otherwise `CONTROL_CENTER_API_PORT` (default `8080`).
- Add `CONTROL_CENTER_SETUP_PIN=2709` to the private Wispbyte environment for the initial Setup bootstrap. Do not commit the real `.env`.
- Health check: `/api/v1/health`. The APK checks this endpoint to verify backend reachability.
- Live bot status: authenticated `GET /api/v1/bots/status` returns Pak Polisi, Pak Camat, AI Manager, and AI Marketing. The endpoint combines Discord supervisor lifecycle state with the existing Telegram Monitor cache populated from Healthchecks.io; it does not create a second heartbeat system.
- `online` requires both Discord `on_ready` and a fresh Healthchecks `up` result. Healthchecks `grace` or a Discord disconnect is shown as `reconnecting`; Healthchecks `down` or a stopped supervisor is `offline`; missing/stale monitor data is `unknown` rather than a false positive.
- The API reads `data/telegram_monitor.sqlite3` (or `TELEGRAM_MONITOR_DB_PATH`) in read-only mode. Keep Telegram Monitor enabled and preserve its database on Wispbyte. The Healthchecks API key and Ping URLs remain private in `.env`; they are never sent to or returned by the APK.
- Bot status is also informed by the in-process supervisors. The API never receives or returns Discord bot tokens.
- Setup creates the first Owner once. After that, account creation and management require an authenticated Owner session.
- The API database is separate from the existing bot databases. Back it up with the other server data.

The Setup PIN is embedded in the current test APK to preserve the agreed PIN. Treat this initial bootstrap flow as test-stage security only; before public production use, replace it with a one-time server-side bootstrap secret that is not embedded in the APK.

The four existing Discord bots run under independent asyncio supervisors in the main Python process. A bot-level failure restarts only that bot, but a full process crash or event-loop stall can still affect all four.

## KOTA FM radio (same Wispbyte application)

KOTA FM is a fifth Discord bot launched as a child OS process by `main.py`. It uses the same Wispbyte application and Python dependencies; no second hosting plan is needed. A KOTA FM process crash is retried with bounded backoff and does not cancel the four existing bot tasks.

The child receives only runtime essentials and `KOTA_FM_*` variables. The four existing bot tokens, AI keys, backup keys, and Telegram credentials are not copied into its environment. On POSIX hosts, KOTA FM runs in its own process session; shutdown sends SIGTERM first and SIGKILL after a 10-second grace period.

### Configure KOTA FM

Keep the bot disabled until its dedicated Discord application token and FFmpeg executable are ready:
- `KOTA_FM_ENABLED=false` (change to `true` only when ready)
- `KOTA_FM_TOKEN=` (dedicated token for the fifth bot; never reuse another bot token)
- `KOTA_FM_VOICE_CHANNEL_ID=1578255816929312859`
- `KOTA_FM_FFMPEG_PATH=ffmpeg` (the FFmpeg executable must exist on the Wispbyte host)

The bot automatically joins when a human enters the configured voice channel, posts its button panel in the voice-channel chat, and deletes that panel after the room has been empty for 60 seconds. After leaving, it waits 120 seconds before rejoining. During cooldown, members receive a notice. The panel supports station selection, pause, resume, stop, volume, and refresh/reconnect. Only members currently in the configured voice channel can use its controls.

Station definitions and HTTPS stream URLs live in `config/kota_fm_stations.json`; up to 15 stations can be added without changing Python code. The initial stream URLs are external broadcaster/directory streams and can change or become unavailable; test each stream from Wispbyte before enabling the bot. The bot does not accept arbitrary stream URLs from Discord messages or buttons.

In `TEST_MODE=true`, the FM process starts only when `TEST_BOTS` includes `fm`, `radio`, or `all`.

This is process-level fault isolation, not a separate security boundary: all processes still share the same Wispbyte container, filesystem, CPU, and RAM quota. A container restart, host-level failure, or resource exhaustion can still affect every bot. PyNaCl is already included in `requirements.txt`; FFmpeg itself is a system executable and is not installed by pip.

## Telegram Monitor (same Wispbyte application)

Telegram Monitor runs as an independently supervised asyncio task inside `main.py`; it does not replace or block the four Discord bot supervisors. Keep the Telegram settings in the same private `.env`. The main runtime requirements already include `aiohttp` and `python-dotenv`.

The monitor is independently supervised: if required environment values are missing or its runtime fails, it logs the reason and retries configuration/startup every 30 seconds. The four Discord bots continue running independently. Do not set Wispbyte `PY_FILE` to `telegram_monitor.py`; keep the startup command `python main.py`.

## Telegram Monitor (standalone)

For local standalone development only, it can still be run directly:

```bash
python bot/telegram_monitor.py
```

Required environment values:
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_OWNER_ID`
- `TELEGRAM_MONITOR_CHAT_ID`
- `HEALTHCHECKS_API_KEY`
- `HEALTHCHECKS_PING_POLISI_URL`
- `HEALTHCHECKS_PING_CAMAT_URL`
- `HEALTHCHECKS_PING_MANAGER_URL`
- `HEALTHCHECKS_PING_MARKETING_URL`

Create four separate Healthchecks.io checks named Pak Polisi, Pak Camat, AI Manager, and AI Marketing. Set each check to expect a ping every 60 seconds with a 120-second grace period, then put each Ping URL into its matching variable. The check names can be overridden with the HEALTHCHECKS_CHECK_NAME_* variables. Use a read-only Healthchecks API key; the monitor matches checks by name so it does not need read-write API access. Keep the Ping URLs, API key, and Telegram token private; do not paste them into chat or commit them to Git.

The Discord supervisor sends a heartbeat only while the corresponding bot is ready. The Telegram Monitor task reads check status from the Healthchecks.io API and sends DOWN/RECOVERED alerts to the configured chat. Owner commands are restricted to the configured Owner ID and chat:
- `/status`
- `/detail polisi|camat|manager|marketing`
- `/riwayat [1-30]` (alias `/history`)

The monitor stores only status transitions and its Telegram update offset. It does not store group conversations. Its SQLite database is included in encrypted full-system backups when present.

## Encrypted backups

The Discord supervisor creates an encrypted full-system backup five minutes after startup, then once every 24 hours. If a backup fails, it logs the error and retries after one hour. Backups include SQLite snapshots, legacy Polisi JSON state when present, and report files; the optional Telegram Monitor database is included when it exists.

Set `AI_BACKUP_ENCRYPTION_KEY` in the private runtime environment. Generate a Fernet-compatible 32-byte URL-safe Base64 key locally and keep it outside Git and Google Drive. New backups use streaming AES-256-GCM encryption and authenticated restore; older Fernet-encrypted backups remain restorable. Without this key, encrypted backup creation is blocked. Keep the key private and retain a separate secure copy; a backup cannot be decrypted without it.

### Google Drive configuration (personal Gmail / My Drive)

Drive upload is optional and disabled by default. For a personal Gmail **My Drive**, use user OAuth so uploaded files are owned by your Google account and count against its storage quota. Do not use a Service Account for personal My Drive uploads; Google Service Accounts do not have personal Drive storage quota.

1. In Google Cloud Console, select the project with the Google Drive API enabled. Configure the OAuth consent screen for the app and add your Gmail account as a test user if the app is in Testing. For unattended backups, set the app publishing status to **In production** after setup; OAuth apps left in Testing issue refresh tokens that expire after 7 days.
2. Create an OAuth Client ID with application type **Desktop app**. Keep the downloaded client secret private.
3. Generate a refresh token for the scope `https://www.googleapis.com/auth/drive` using that OAuth client. Use Google's OAuth authorization-code flow with offline access and consent so a refresh token is issued. Keep the refresh token private; never paste it into chat or commit it.
4. Set these values in the private runtime `.env`:
   - `GOOGLE_DRIVE_ENABLED=true`
   - `GOOGLE_DRIVE_FOLDER_ID=<ID folder induk di My Drive>`
   - `GOOGLE_OAUTH_CLIENT_ID=<OAuth client ID>`
   - `GOOGLE_OAUTH_CLIENT_SECRET=<OAuth client secret>`
   - `GOOGLE_OAUTH_REFRESH_TOKEN=<refresh token>`
5. The Gmail account that authorized OAuth must own the parent folder or have **Editor** access to it. The backup process creates and manages its five child folders under that parent.

When all three OAuth values are set, the backup module uses OAuth refresh-token authentication. If they are all empty, it retains the Service Account authentication path for a properly configured Shared Drive. If only some OAuth values are set, startup of a Drive operation fails with a configuration error instead of silently switching accounts.

At first upload the bot creates/reuses five folders inside the parent folder: `DATABASE_UTAMA`, `DATABASE_ALTERNATIF`, `ARSIP`, `KONFIGURASI`, and `MANIFEST_BACKUP`. Encrypted backup uploads are downloaded again and SHA-256 checked before they are treated as verified. The sanitized `env.example` may be stored in `KONFIGURASI`; the live `.env`, OAuth client secret, refresh token, service-account JSON, bot tokens, and API keys must never be uploaded as plaintext.

### DB1 / DB2 recovery

The primary AI-worker database is `data/ai_workers.sqlite3`; the emergency database is `data/ai_workers_emergency.sqlite3`. DB2 is not a continuously mirrored database. It is activated only if startup integrity checks find DB1 unhealthy and a valid encrypted Drive backup can be recovered.

Recovery preserves an encrypted forensic copy of the original DB1 (including existing WAL/SHM files) in `ARSIP`, restores a valid backup into isolated DB2, checks SQLite integrity, and verifies a new post-recovery backup before starting the four Discord bots against DB2. The original DB1 is not overwritten. If Drive credentials, encryption key, backup integrity, or verification are unavailable, startup fails closed rather than silently starting against an unverified database. Do not manually delete or rename DB1/DB2 during recovery.

Local retention keeps the three newest encrypted KOTA KITA backup archives and does not delete unrelated files. Test restore and recovery on a separate staging environment before relying on it in production.
