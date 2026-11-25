# KOTA-KITA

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
- `/history [1-30]`

The monitor stores only status transitions and its Telegram update offset. It does not store group conversations. Its SQLite database is included in encrypted full-system backups when present.
