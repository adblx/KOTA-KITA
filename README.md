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

## Deploy Telegram Monitor separately

Upload the contents of `kota-kita-telegram-monitor.zip` to its own hosting service. Install its smaller dependency set:

```bash
pip install -r requirements-telegram-monitor.txt
```

Start it with:

```bash
python telegram_monitor.py
```

Configure its private environment variables on that host. Telegram Monitor is a separate process and is not started by `main.py`.

## Telegram Monitor (standalone)

Run this process separately from the four Discord bots:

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

Set `AI_BACKUP_ENCRYPTION_KEY` in the private runtime environment. Generate a Fernet-compatible 32-byte URL-safe Base64 key locally and keep it outside Git and Google Drive. New backups use streaming AES-256-GCM encryption and authenticated restore; older Fernet-encrypted backups remain restorable. Without this key, backup creation is blocked. Google Drive upload is optional and remains disabled unless `GOOGLE_DRIVE_ENABLED=true` and its OAuth settings and folder ID are configured.

Local retention keeps the three newest encrypted KOTA KITA backup archives and does not delete unrelated files. Restore is inspection-only: it decrypts into a new staging folder and verifies SQLite integrity and legacy Polisi state. It does not overwrite live production databases. Test restoration on a separate staging environment before any manual production recovery.
