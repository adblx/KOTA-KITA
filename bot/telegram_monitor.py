"""Standalone Owner-only Telegram monitor for four Healthchecks.io checks."""
from __future__ import annotations
BOT_METADATA = {"id": "telegram_monitor", "name": "KOTA KITA Monitor", "icon": None}


import asyncio
import logging
import os
import sqlite3
import ssl
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import aiohttp
import certifi
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
OWNER_ID_RAW = os.getenv("TELEGRAM_OWNER_ID", "").strip()
CHAT_ID_RAW = os.getenv("TELEGRAM_MONITOR_CHAT_ID", "").strip()
HEALTHCHECKS_API_KEY = os.getenv("HEALTHCHECKS_API_KEY", "").strip()
try:
    POLL_SECONDS = int(os.getenv("TELEGRAM_MONITOR_POLL_SECONDS", "60"))
except ValueError:
    POLL_SECONDS = 60
POLL_SECONDS = max(30, min(300, POLL_SECONDS))
DB_PATH = Path(os.getenv("TELEGRAM_MONITOR_DB_PATH", "data/telegram_monitor.sqlite3"))
if not DB_PATH.is_absolute():
    DB_PATH = ROOT / DB_PATH

CHECK_ENV = {
    "Pak Polisi": "HEALTHCHECKS_PING_POLISI_URL",
    "Pak Camat": "HEALTHCHECKS_PING_CAMAT_URL",
    "AI Manager": "HEALTHCHECKS_PING_MANAGER_URL",
    "AI Marketing": "HEALTHCHECKS_PING_MARKETING_URL",
}
def required_int(value: str, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} harus berupa ID angka.") from exc


def check_id_from_ping_url(value: str, name: str) -> str:
    parsed = urlparse(value.strip())
    check_id = parsed.path.strip("/").split("/")[-1]
    if parsed.scheme != "https" or parsed.netloc not in {"hc-ping.com", "www.hc-ping.com"} or not check_id:
        raise RuntimeError(f"{name} harus berupa URL ping Healthchecks.io yang valid.")
    return check_id



def load_settings() -> dict:
    missing = [
        name for name, value in (
            ("TELEGRAM_BOT_TOKEN", BOT_TOKEN),
            ("TELEGRAM_OWNER_ID", OWNER_ID_RAW),
            ("TELEGRAM_MONITOR_CHAT_ID", CHAT_ID_RAW),
            ("HEALTHCHECKS_API_KEY", HEALTHCHECKS_API_KEY),
        ) if not value
    ]
    missing.extend(
        name for name in CHECK_ENV.values()
        if not os.getenv(name, "").strip()
    )
    if missing:
        raise RuntimeError(
            "Konfigurasi Telegram Monitor belum lengkap: "
            + ", ".join(missing)
        )

    check_ids = {
        label: check_id_from_ping_url(os.environ[env_name], env_name)
        for label, env_name in CHECK_ENV.items()
    }
    if len(set(check_ids.values())) != len(check_ids):
        raise RuntimeError(
            "Setiap bot wajib memakai Ping URL Healthchecks yang berbeda."
        )

    checks = {label: label for label in CHECK_ENV}

    settings = {
        "bot_token": BOT_TOKEN,
        "owner_id": required_int(OWNER_ID_RAW, "TELEGRAM_OWNER_ID"),
        "chat_id": required_int(CHAT_ID_RAW, "TELEGRAM_MONITOR_CHAT_ID"),
        "api_key": HEALTHCHECKS_API_KEY,
        "checks": checks,
        "check_ids": check_ids,
        "poll_seconds": POLL_SECONDS,
        "db_path": DB_PATH,
    }

    logging.info(
        "Telegram config: owner_id=%s, chat_id=%s",
        settings["owner_id"],
        settings["chat_id"],
    )

    return settings

@contextmanager
def db_connection(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    try:
        with conn:
            yield conn
    finally:
        if os.name == "posix":
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(path) + suffix)
                if candidate.exists():
                    os.chmod(candidate, 0o600)
        conn.close()


class MonitorStore:
    def __init__(self, path: Path):
        self.path = path
        with db_connection(path) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS check_state (
                    check_name TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    last_ping TEXT,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS status_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    check_name TEXT NOT NULL,
                    old_status TEXT,
                    new_status TEXT NOT NULL,
                    occurred_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS monitor_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)

    def update_status(self, name: str, status: str, last_ping: str | None) -> str | None:
        now = datetime.now(timezone.utc).isoformat()
        with db_connection(self.path) as conn:
            row = conn.execute(
                "SELECT status FROM check_state WHERE check_name=?",
                (name,),
            ).fetchone()
            old_status = row["status"] if row else None
            conn.execute("""
                INSERT INTO check_state(check_name, status, last_ping, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(check_name) DO UPDATE SET
                    status=excluded.status,
                    last_ping=excluded.last_ping,
                    updated_at=excluded.updated_at
            """, (name, status, last_ping, now))
            if old_status != status:
                conn.execute("""
                    INSERT INTO status_events(check_name, old_status, new_status, occurred_at)
                    VALUES (?, ?, ?, ?)
                """, (name, old_status, status, now))
                conn.execute("""
                    DELETE FROM status_events
                    WHERE id NOT IN (
                        SELECT id FROM status_events ORDER BY id DESC LIMIT 1000
                    )
                """)
        return old_status

    def get_statuses(self) -> list[dict]:
        with db_connection(self.path) as conn:
            rows = conn.execute(
                "SELECT check_name, status, last_ping, updated_at FROM check_state ORDER BY check_name"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_status(self, name: str) -> dict | None:
        with db_connection(self.path) as conn:
            row = conn.execute(
                "SELECT check_name, status, last_ping, updated_at FROM check_state WHERE check_name=?",
                (name,),
            ).fetchone()
        return dict(row) if row else None

    def get_offset(self) -> int | None:
        with db_connection(self.path) as conn:
            row = conn.execute(
                "SELECT value FROM monitor_meta WHERE key='telegram_update_offset'"
            ).fetchone()
        return int(row["value"]) if row else None

    def set_offset(self, offset: int) -> None:
        with db_connection(self.path) as conn:
            conn.execute(
                "INSERT INTO monitor_meta(key, value) VALUES('telegram_update_offset', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(offset),),
            )

    def get_history(self, limit: int = 10) -> list[dict]:
        limit = max(1, min(30, int(limit)))
        with db_connection(self.path) as conn:
            rows = conn.execute("""
                SELECT check_name, old_status, new_status, occurred_at
                FROM status_events ORDER BY id DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(row) for row in rows]


class TelegramMonitor:
    def __init__(self, settings: dict):
        self.settings = settings
        self.store = MonitorStore(settings["db_path"])
        self.session: aiohttp.ClientSession | None = None
        self.offset: int | None = self.store.get_offset()

    
    async def api_json(
        self,
        url: str,
        *,
        headers: dict | None = None,
        payload: dict | None = None,
    ):
        timeout = aiohttp.ClientTimeout(total=40)

        async with self.session.request(
            "POST" if payload is not None else "GET",
            url,
            headers=headers,
            json=payload,
            timeout=timeout,
        ) as response:
            raw = await response.text()

            try:
                body = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"HTTP {response.status}: respons API bukan JSON: {raw[:300]}"
                ) from exc

            if response.status >= 400:
                description = (
                    body.get("description")
                    or body.get("message")
                    or raw[:300]
                    if isinstance(body, dict)
                    else raw[:300]
                )
                raise RuntimeError(
                    f"HTTP {response.status}: {description}"
                )

            return body


    async def telegram(self, method: str, payload: dict):
        url = f"https://api.telegram.org/bot{self.settings['bot_token']}/{method}"
        result = await self.api_json(url, payload=payload)
        if not result.get("ok"):
            description = result.get("description") or "unknown API error"
            raise RuntimeError(f"Telegram API {method} failed: {description}")
        return result.get("result")

    async def send_alert(self, text: str):
        await self.telegram("sendMessage", {
            "chat_id": self.settings["chat_id"],
            "text": text,
            "disable_web_page_preview": True,
        })

    async def fetch_checks(self) -> dict[str, dict]:
        headers = {"X-Api-Key": self.settings["api_key"]}
        matched = {}
        for label, check_id in self.settings["check_ids"].items():
            try:
                item = await self.api_json(
                    f"https://healthchecks.io/api/v3/checks/{check_id}",
                    headers=headers,
                )
            except RuntimeError as exc:
                if str(exc).startswith("HTTP 404"):
                    logging.warning("Healthchecks check tidak ditemukan untuk %s.", label)
                    continue
                raise
            if not isinstance(item, dict) or not isinstance(item.get("status"), str):
                raise RuntimeError(f"Healthchecks API returned an invalid check for {label}")
            matched[label] = item
        return matched

    async def monitor_once(self):
        checks = await self.fetch_checks()
        for name in self.settings["checks"]:
            item = checks.get(name)
            previous = await asyncio.to_thread(self.store.get_status, name)
            old_status = previous["status"] if previous else None

            if item is None:
                status, last_ping = "unknown", None
                if old_status != status:
                    logging.error("Healthchecks check tidak ditemukan atau namanya ambigu: %s", name)
                    await self.send_alert(
                        f"⚠️ CHECK TIDAK TERSEDIA: {name}\n"
                        "Check tidak ditemukan atau namanya tidak unik di Healthchecks.io. "
                        "Status bot tidak dapat dipastikan."
                    )
                await asyncio.to_thread(self.store.update_status, name, status, last_ping)
                continue

            status = str(item.get("status", "unknown")).lower()
            if status not in {"up", "down", "grace", "paused", "new"}:
                status = "unknown"
            last_ping = item.get("last_ping")
            if old_status != status:
                if status == "down":
                    await self.send_alert(f"🔴 DOWN: {name}\nHealthchecks.io mendeteksi bot tidak mengirim heartbeat.")
                elif status == "grace":
                    await self.send_alert(f"🟠 TERLAMBAT: {name}\nBot belum mengirim heartbeat; masih dalam grace period.")
                elif status == "up" and old_status in {"down", "grace"}:
                    await self.send_alert(f"🟢 RECOVERED: {name}\nHeartbeat bot kembali normal.")
                elif status == "up" and old_status == "unknown":
                    await self.send_alert(
                        f"🟢 CHECK KEMBALI TERDETEKSI: {name}\n"
                        "Check Healthchecks.io sudah ditemukan kembali dan heartbeat berstatus UP."
                    )
            # Save only after the alert succeeds, so transient Telegram failures retry.
            await asyncio.to_thread(self.store.update_status, name, status, last_ping)
    
    async def monitor_loop(self):
        while True:
            try:
                await self.monitor_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception(
                    "Telegram Monitor gagal memeriksa Healthchecks."
                )

            await asyncio.sleep(self.settings["poll_seconds"])

    async def handle_update(self, update: dict):
        message = update.get("message")
        if not isinstance(message, dict):
            return
        sender = message.get("from") or {}
        chat = message.get("chat") or {}
        if sender.get("id") != self.settings["owner_id"] or chat.get("id") != self.settings["chat_id"]:
            return

        text = message.get("text", "")
        if not isinstance(text, str) or not text.startswith("/"):
            return
        parts = text.split()
        command = parts[0].split("@", 1)[0].lower()
        reply = None

        if command == "/status":
            statuses = await asyncio.to_thread(self.store.get_statuses)
            if not statuses:
                reply = "Belum ada status. Pemeriksaan pertama sedang menunggu."
            else:
                labels = {name: status for name, status in (
                    (row["check_name"], row["status"]) for row in statuses
                )}
                reply = "\n".join(
                    f"{name}: {labels.get(name, 'BELUM ADA DATA').upper()}"
                    for name in self.settings["checks"]
                )
        elif command == "/detail":
            aliases = {
                "polisi": "Pak Polisi",
                "camat": "Pak Camat",
                "manager": "AI Manager",
                "marketing": "AI Marketing",
            }
            key = parts[1].lower() if len(parts) > 1 else ""
            name = aliases.get(key)
            if not name:
                reply = "Gunakan: /detail polisi|camat|manager|marketing"
            else:
                row = await asyncio.to_thread(self.store.get_status, name)
                if not row:
                    reply = f"{name}: belum ada data status."
                else:
                    reply = (
                        f"{name}\nStatus: {row['status'].upper()}\n"
                        f"Last ping: {row['last_ping'] or 'belum ada'}\n"
                        f"Diperbarui: {row['updated_at']}"
                    )
        elif command in {"/history", "/riwayat"}:
            limit = 10
            if len(parts) > 1:
                try:
                    limit = max(1, min(30, int(parts[1])))
                except ValueError:
                    reply = "Jumlah riwayat harus angka 1–30."
            if reply is None:
                events = await asyncio.to_thread(self.store.get_history, limit)
                reply = "\n".join(
                    f"{event['occurred_at']} | {event['check_name']}: "
                    f"{(event['old_status'] or 'awal').upper()} → {event['new_status'].upper()}"
                    for event in events
                ) or "Belum ada riwayat perubahan status."
        elif command in {"/start", "/help"}:
            reply = (
                "KOTA KITA Monitor\n"
                "/status — status empat bot\n"
                "/detail polisi|camat|manager|marketing — detail bot\n"
                "/riwayat [1-30] — riwayat perubahan status"
            )

        if reply:
            await self.telegram("sendMessage", {
                "chat_id": self.settings["chat_id"],
                "text": reply,
                "disable_web_page_preview": True,
            })

    async def process_updates(self, updates: list[dict]) -> None:
        for update in updates or []:
            next_offset = int(update["update_id"]) + 1
            await self.handle_update(update)
            await asyncio.to_thread(self.store.set_offset, next_offset)
            self.offset = next_offset


    async def telegram_loop(self):
        while True:
            try:
                params = {
                    "timeout": 30,
                    "allowed_updates": ["message"],
                }

                if self.offset is not None:
                    params["offset"] = self.offset

                updates = await self.telegram("getUpdates", params)
                await self.process_updates(updates)

            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception(
                    "Telegram polling gagal. Mencoba kembali dalam 5 detik."
                )
                await asyncio.sleep(5)

    
    async def run(self):
        timeout = aiohttp.ClientTimeout(total=40)
        ssl_context = ssl.create_default_context(cafile=certifi.where())
        connector = aiohttp.TCPConnector(ssl=ssl_context)

        async with aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
        ) as session:
            self.session = session

            logging.info("Telegram Monitor: koneksi HTTP siap.")

            try:
                await self.send_alert(
                    "🟢 KOTA KITA Monitor aktif."
                )
                logging.info(
                    "Telegram Monitor: notifikasi startup berhasil dikirim."
                )
            except Exception:
                logging.exception(
                    "Telegram Monitor: gagal mengirim notifikasi startup."
                )

            await asyncio.gather(
                self.monitor_loop(),
                self.telegram_loop(),
            )

async def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = load_settings()
    monitor = TelegramMonitor(settings)
    await monitor.run()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("KOTA KITA Monitor dihentikan.")
