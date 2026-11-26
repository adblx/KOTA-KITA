# KOTA-KITA

## Deploy four Discord bots on Wispbyte

Use Python 3.11 and upload the contents of `kota-kita-discord-runtime.zip` to the Discord bot application directory. Install dependencies with:

```bash
pip install -r requirements.txt
```

Set the Wispbyte startup command to:

```bash
python main.py
```

The runtime package intentionally excludes `.env`, `data/`, legacy state files, tests, and the old `Bot.zip`. Keep the existing private `.env`, production `data/` directory, and root `violations.json` / `pending_punishments.json` files intact when updating code; Polisi may need the JSON files as one-time migration sources if its SQLite store has not been initialized. Do not replace `.env` with `env.example`; use `env.example` only as a reference for variable names. Replace previously committed credentials with newly rotated values before startup. Back up production databases before any manual file replacement.

The four Discord bots run under independent supervisors in one Python process. A bot-level failure restarts only that bot; a full process crash or event-loop stall can still affect all four.

## Telegram Monitor (same Wispbyte application)

Telegram Monitor runs as an independently supervised asyncio task inside `main.py`; it does not replace or block the four Discord bot supervisors. Keep the Telegram settings in the same private `.env`. The main runtime requirements already include `aiohttp` and `python-dotenv`.

The monitor is optional at startup: if its required environment values are missing, it logs that it is disabled and the four Discord bots continue running. If its runtime fails after configuration succeeds, only the Telegram monitor task is retried. Do not set Wispbyte `PY_FILE` to `telegram_monitor.py`; keep the startup command `python main.py`.

## Telegram Monitor (standalone)

For local standalone development only, it can still be run directly:

```bash
python telegram_monitor.py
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

The Discord supervisor sends a heartbeat only while the corresponding bot is ready. The standalone Telegram process reads check status from the Healthchecks.io API and sends DOWN/RECOVERED alerts to the configured chat. Owner commands are restricted to the configured Owner ID and chat:
- `/status`
- `/detail polisi|camat|manager|marketing`
- `/riwayat [1-30]` (alias `/history`)

The monitor stores only status transitions and its Telegram update offset. It does not store group conversations. Its SQLite database is included in encrypted full-system backups when present.

## Encrypted backups

The Discord supervisor creates an encrypted full-system backup five minutes after startup, then once every 24 hours. If a backup fails, it logs the error and retries after one hour. Backups include SQLite snapshots, legacy Polisi JSON state when present, and report files; the optional Telegram Monitor database is included when it exists.

Set `AI_BACKUP_ENCRYPTION_KEY` in the private runtime environment. Generate a Fernet-compatible 32-byte URL-safe Base64 key locally and keep it outside Git and Google Drive. New backups use streaming AES-256-GCM encryption and authenticated restore; older Fernet-encrypted backups remain restorable. Without this key, encrypted backup creation is blocked. Keep the key private and retain a separate secure copy; a backup cannot be decrypted without it.

### Google Drive configuration (Service Account)

Drive upload is optional and disabled by default. To enable it on Wispbyte:

1. Create a Google Cloud service account and enable the Google Drive API in its project.
2. Create/download its JSON key and upload that file privately to the bot application directory. Do not commit it to Git, put it in the runtime ZIP, or paste its contents into chat.
3. Create a dedicated parent folder in Google Drive and share that folder with the service account's `client_email` as **Editor**.
4. Set these private environment values on Wispbyte:
   - `GOOGLE_DRIVE_ENABLED=true`
   - `GOOGLE_DRIVE_FOLDER_ID=<ID folder induk>`
   - `GOOGLE_APPLICATION_CREDENTIALS=google-service-account.json` (or the actual private key-file path)
5. Keep `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`, and `GOOGLE_OAUTH_REFRESH_TOKEN` empty; this implementation authenticates with the Service Account JSON, not OAuth refresh tokens.

At first upload the bot creates/reuses five folders inside the parent folder: `DATABASE_UTAMA`, `DATABASE_ALTERNATIF`, `ARSIP`, `KONFIGURASI`, and `MANIFEST_BACKUP`. Encrypted backup uploads are downloaded again and SHA-256 checked before they are treated as verified. The sanitized `env.example` may be stored in `KONFIGURASI`; the live `.env`, service-account JSON, bot tokens, and API keys must never be uploaded as plaintext.

### DB1 / DB2 recovery

The primary AI-worker database is `data/ai_workers.sqlite3`; the emergency database is `data/ai_workers_emergency.sqlite3`. DB2 is not a continuously mirrored database. It is activated only if startup integrity checks find DB1 unhealthy and a valid encrypted Drive backup can be recovered.

Recovery preserves an encrypted forensic copy of the original DB1 (including existing WAL/SHM files) in `ARSIP`, restores a valid backup into isolated DB2, checks SQLite integrity, and verifies a new post-recovery backup before starting the four Discord bots against DB2. The original DB1 is not overwritten. If Drive credentials, encryption key, backup integrity, or verification are unavailable, startup fails closed rather than silently starting against an unverified database. Do not manually delete or rename DB1/DB2 during recovery.

Local retention keeps the three newest encrypted KOTA KITA backup archives and does not delete unrelated files. Test restore and recovery on a separate staging environment before relying on it in production.
