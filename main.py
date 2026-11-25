from __future__ import annotations

import asyncio
import importlib
import logging
from pathlib import Path

import discord
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

ACTIVE_CLIENTS = {}
ACTIVE_TOKENS = {}
BACKUP_INITIAL_DELAY_SECONDS = 300
BACKUP_INTERVAL_SECONDS = 24 * 60 * 60
BACKUP_RETRY_SECONDS = 60 * 60

def retry_delay(attempt: int) -> int:
    """Exponential retry delay capped at five minutes."""
    return min(5 * (2 ** min(max(0, attempt), 6)), 300)


async def wait_before_retry(label: str, attempt: int, reason: str) -> int:
    delay = retry_delay(attempt)
    next_attempt = attempt + 1
    logging.warning(
        "%s akan dicoba kembali dalam %s detik "
        "(percobaan ke-%s; alasan=%s).",
        label,
        delay,
        next_attempt,
        reason,
    )
    await asyncio.sleep(delay)
    return next_attempt


async def backup_loop() -> None:
    """Create one encrypted backup daily; retry hourly after failures."""
    await asyncio.sleep(BACKUP_INITIAL_DELAY_SECONDS)
    while True:
        try:
            # Backup is optional: its imports/configuration must never block bot startup.
            from ai_workers.backup_job import create_and_upload_backup

            result = await create_and_upload_backup()
            logging.info(
                "Backup KOTA KITA berhasil: file=%s database=%s drive_upload=%s",
                result["backup_file"],
                result["database_count"],
                result["uploaded_count"],
            )
            delay = BACKUP_INTERVAL_SECONDS
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception(
                "Backup KOTA KITA gagal. Tidak ada file plaintext yang boleh "
                "dianggap sebagai backup; akan dicoba kembali dalam satu jam."
            )
            delay = BACKUP_RETRY_SECONDS
        await asyncio.sleep(delay)


async def run_heartbeat(label: str, client) -> None:
    """Keep optional monitoring failures outside the bot lifecycle."""
    while not client.is_closed():
        try:
            from ai_workers.healthchecks import heartbeat_loop

            await heartbeat_loop(label, client)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception(
                "Healthchecks gagal untuk %s; bot tetap berjalan. "
                "Heartbeat akan dicoba kembali.",
                label,
            )
            await asyncio.sleep(30)


def create_bot(label: str, restarting: bool = False):
    """Return a fresh client, token, and owning module for one production bot."""
    module_names = {
        "Pak Polisi": "bot.polisi",
        "Pak Camat": "bot.camat",
        "AI Manager": "bot.manager",
        "AI Marketing": "bot.marketing",
    }
    module_name = module_names[label]

    module = importlib.import_module(module_name)
    if restarting and label in ("Pak Polisi", "Pak Camat"):
        module = importlib.reload(module)

    if label == "AI Manager":
        client, token = module.create_manager_bot()
    elif label == "AI Marketing":
        client, token = module.create_marketing_bot()
    else:
        client, token = module.bot, module.TOKEN

    return client, token, module


def connect_live_clients(label: str, client) -> None:
    """Keep Manager's destination picker pointed at Marketing's live cache."""
    if label == "AI Marketing":
        manager = ACTIVE_CLIENTS.get("AI Manager")
        if manager is not None:
            manager.marketing_bot = client
    elif label == "AI Manager":
        client.marketing_bot = ACTIVE_CLIENTS.get("AI Marketing")


async def close_bot(label: str, client, module) -> None:
    shutdown = getattr(module, "shutdown", None)

    try:
        if shutdown is not None:
            try:
                await shutdown()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Shutdown khusus %s gagal.", label)
    finally:
        if not client.is_closed():
            try:
                await client.close()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Gagal menutup client %s.", label)


async def supervise_bot(label: str) -> None:
    attempt = 0
    restarting = False
    loop = asyncio.get_running_loop()

    while True:
        try:
            client, token, module = create_bot(label, restarting)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception(
                "%s gagal dibuat karena import atau konfigurasi. "
                "Supervisor tetap aktif dan akan mencoba ulang.",
                label,
            )
            attempt = await wait_before_retry(
                label, attempt, "pembuatan bot / import / konfigurasi"
            )
            restarting = True
            continue

        if token in ACTIVE_TOKENS.values():
            logging.critical(
                "Token %s sama dengan token bot lain. "
                "Bot ini tidak dijalankan; periksa token di environment.",
                label,
            )
            await close_bot(label, client, module)
            attempt = await wait_before_retry(
                label, attempt, "token duplikat"
            )
            restarting = True
            continue

        ACTIVE_TOKENS[label] = token
        ACTIVE_CLIENTS[label] = client
        started_at = loop.time()
        heartbeat_task = asyncio.create_task(
            run_heartbeat(label, client),
            name=f"healthcheck:{label}",
        )

        async def trace_command_error(ctx, error):
            command_name = (
                ctx.command.qualified_name if ctx.command else "unknown"
            )
            logging.error(
                "[COMMAND ERROR] Bot=%s | Bot ID=%s | Command=%s | ErrorType=%s",
                label,
                client.user.id if client.user else "Belum login",
                command_name,
                type(error).__name__,
            )

        try:
            connect_live_clients(label, client)
            client.add_listener(trace_command_error, "on_command_error")
            logging.info("Menjalankan %s...", label)
            await client.start(token)
            logging.warning(
                "%s berhenti tanpa shutdown aplikasi; instance akan dibuat ulang.",
                label,
            )
        except asyncio.CancelledError:
            raise
        except (discord.LoginFailure, discord.PrivilegedIntentsRequired) as exc:
            logging.critical(
                "%s gagal login atau privileged intents: %s. "
                "Supervisor tetap aktif dan akan mencoba ulang.",
                label,
                exc,
            )
        except Exception:
            logging.exception(
                "%s mengalami kegagalan; hanya bot ini yang di-restart.",
                label,
            )
        finally:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
            try:
                await close_bot(label, client, module)
            finally:
                if ACTIVE_CLIENTS.get(label) is client:
                    ACTIVE_CLIENTS.pop(label, None)
                if ACTIVE_TOKENS.get(label) == token:
                    ACTIVE_TOKENS.pop(label, None)
                if label == "AI Marketing":
                    manager = ACTIVE_CLIENTS.get("AI Manager")
                    if (
                        manager is not None
                        and getattr(manager, "marketing_bot", None) is client
                    ):
                        manager.marketing_bot = None

        if loop.time() - started_at >= 300:
            attempt = 0

        attempt = await wait_before_retry(
            label, attempt, "koneksi terputus atau kegagalan runtime"
        )
        restarting = True


async def guarded_supervisor(
    label: str,
    shutdown_event: asyncio.Event | None = None,
) -> None:
    """Keep one bot's supervisor alive without coupling it to other bots."""
    while True:
        try:
            await supervise_bot(label)
            logging.critical(
                "Supervisor %s berhenti tanpa diminta; akan dijalankan ulang.",
                label,
            )
        except asyncio.CancelledError:
            if shutdown_event is None or shutdown_event.is_set():
                raise
            logging.warning(
                "Supervisor %s dibatalkan di luar shutdown aplikasi; "
                "hanya bot ini yang akan dipulihkan.",
                label,
            )
        except Exception:
            logging.exception(
                "Supervisor %s mengalami kesalahan tak terduga; "
                "akan dijalankan ulang.",
                label,
            )

        if shutdown_event is not None and shutdown_event.is_set():
            return

        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            if shutdown_event is None or shutdown_event.is_set():
                raise
            logging.warning(
                "Masa tunggu supervisor %s dibatalkan; mencoba ulang lokal.",
                label,
            )

        if shutdown_event is not None and shutdown_event.is_set():
            return


async def main() -> None:
    labels = ("Pak Polisi", "Pak Camat", "AI Manager", "AI Marketing")
    shutdown_event = asyncio.Event()
    tasks = [
        asyncio.create_task(
            guarded_supervisor(label, shutdown_event),
            name=f"supervisor:{label}",
        )
        for label in labels
    ]
    backup_task = asyncio.create_task(backup_loop(), name="daily-backup")

    try:
        await asyncio.gather(*tasks)
    finally:
        shutdown_event.set()
        for task in (*tasks, backup_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, backup_task, return_exceptions=True)

        clients = list(ACTIVE_CLIENTS.items())
        await asyncio.gather(
            *(
                client.close()
                for _, client in clients
                if not client.is_closed()
            ),
            return_exceptions=True,
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Kota Kita dihentikan oleh Owner.")
