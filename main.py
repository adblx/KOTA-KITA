from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import signal
import shutil
import sqlite3
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path

import discord
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False)

from control_center_api import set_bot_runtime_status, start_control_center_api

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

ACTIVE_CLIENTS = {}
ACTIVE_TOKENS = {}
BACKUP_INITIAL_DELAY_SECONDS = 300
BACKUP_INTERVAL_SECONDS = 24 * 60 * 60
BACKUP_RETRY_SECONDS = 60 * 60

TEST_MODE = os.getenv("TEST_MODE", "false").strip().lower() in {"1", "true", "yes", "on"}
TEST_BOTS = {
    item.strip().lower()
    for item in os.getenv("TEST_BOTS", "").split(",")
    if item.strip()
}
BOT_TEST_NAMES = {
    "polisi": "Pak Polisi",
    "camat": "Pak Camat",
    "manager": "AI Manager",
    "marketing": "AI Marketing",
    "cupid": "Pak Cupid",
}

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
        "Pak Cupid": "bot.cupid",
    }
    module_name = module_names[label]

    module = importlib.import_module(module_name)
    if restarting and label in ("Pak Polisi", "Pak Camat", "Pak Cupid"):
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
        set_bot_runtime_status(label, "starting", "Supervisor sedang menyiapkan bot.")
        try:
            client, token, module = create_bot(label, restarting)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            set_bot_runtime_status(label, "offline", f"Gagal menyiapkan bot: {type(exc).__name__}")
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
            set_bot_runtime_status(label, "offline", "Token Discord duplikat; bot tidak dijalankan.")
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

        set_bot_runtime_status(label, "connecting", "Menyiapkan koneksi ke Discord.")
        ACTIVE_TOKENS[label] = token
        ACTIVE_CLIENTS[label] = client

        async def mark_bot_ready():
            user_id = getattr(getattr(client, "user", None), "id", None)
            set_bot_runtime_status(label, "online", "Terhubung dan siap di Discord.", user_id)

        async def mark_bot_disconnected():
            user_id = getattr(getattr(client, "user", None), "id", None)
            set_bot_runtime_status(label, "reconnecting", "Koneksi Discord terputus; mencoba tersambung kembali.", user_id)

        client.add_listener(mark_bot_ready, "on_ready")
        client.add_listener(mark_bot_disconnected, "on_disconnect")
        # RESUME tidak memicu on_ready; tanpa ini status tetap "reconnecting".
        client.add_listener(mark_bot_ready, "on_resumed")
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
            set_bot_runtime_status(label, "offline", f"Gagal login Discord: {type(exc).__name__}")
            logging.critical(
                "%s gagal login atau privileged intents: %s. "
                "Supervisor tetap aktif dan akan mencoba ulang.",
                label,
                exc,
            )
        except Exception as exc:
            set_bot_runtime_status(label, "offline", f"Koneksi gagal: {type(exc).__name__}")
            logging.exception(
                "%s mengalami kegagalan; hanya bot ini yang di-restart.",
                label,
            )
        finally:
            set_bot_runtime_status(label, "offline", "Bot tidak aktif; supervisor menunggu percobaan berikutnya.")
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


def prepare_primary_database() -> None:
    """Use an isolated DB2 only when DB1 fails integrity checks; never overwrite DB1."""
    from ai_workers import config

    primary = Path(config.DB_PATH)
    if not primary.is_absolute():
        primary = config.PROJECT_ROOT / primary
    if not primary.exists():
        return  # Fresh installation: Database creates DB1 normally.

    try:
        uri = primary.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=5) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()
        if result and result[0] == "ok":
            return
        reason = "SQLite integrity_check did not return ok"
    except (sqlite3.DatabaseError, OSError) as exc:
        reason = type(exc).__name__

    logging.critical(
        "DB1 tidak sehat (%s). Proses masuk fail-closed; memulihkan DB2 dari backup Drive.",
        reason,
    )
    if not config.DRIVE_ENABLED or not config.BACKUP_ENCRYPTION_KEY:
        raise RuntimeError(
            "DB1 tidak sehat dan Google Drive/AES-GCM belum siap. "
            "Bot tidak dijalankan agar database rusak tidak menerima transaksi."
        )

    emergency = Path(config.DB2_PATH)
    if not emergency.is_absolute():
        emergency = config.PROJECT_ROOT / emergency
    if emergency.resolve() == primary.resolve():
        raise RuntimeError("DB1 dan DB2 tidak boleh menunjuk file yang sama.")
    if emergency.is_symlink():
        raise RuntimeError("DB2 tidak boleh berupa symlink.")
    emergency.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    from ai_workers.backup_job import restore_latest_drive_backup, _run_backup
    from ai_workers.drive_backup import upload_file
    from ai_workers.storage import encrypt_file_streaming

    # Preserve an encrypted forensic copy of DB1 before emergency recovery.
    pre_recovery = Path(tempfile.mkdtemp(prefix=".kota-db1-pre-recovery-", dir=emergency.parent))
    try:
        raw_copy = pre_recovery / ("pre-recovery-db1-" + uuid.uuid4().hex + ".zip")
        with zipfile.ZipFile(raw_copy, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
            for source in (primary, Path(str(primary) + "-wal"), Path(str(primary) + "-shm")):
                if source.is_file() and not source.is_symlink():
                    bundle.write(source, source.name)
        encrypted_copy = Path(
            encrypt_file_streaming(str(raw_copy), config.BACKUP_ENCRYPTION_KEY)
        )
        uploaded = upload_file(str(encrypted_copy), category="ARSIP")
        if not uploaded.get("verified"):
            raise RuntimeError("Pre-recovery DB1 archive was not verified on Drive.")
    finally:
        shutil.rmtree(pre_recovery, ignore_errors=True)

    restore_root = Path(tempfile.mkdtemp(prefix=".kota-db2-restore-", dir=emergency.parent))
    extracted = restore_root / "verified"
    staged_db = restore_root / "ai_workers.sqlite3"
    try:
        restore_latest_drive_backup(str(extracted))
        source_db = extracted / "databases" / "ai_workers.sqlite3"
        if source_db.is_symlink() or not source_db.is_file():
            raise RuntimeError("Backup Drive tidak memuat DB1 yang valid.")
        shutil.copyfile(source_db, staged_db)
        with sqlite3.connect(staged_db.resolve().as_uri() + "?mode=ro", uri=True) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError("DB2 gagal verifikasi integritas setelah restore.")
        os.chmod(staged_db, 0o600)
        os.replace(staged_db, emergency)
        os.environ["AI_WORKER_DB_PATH"] = str(emergency)
        config.DB_PATH = str(emergency)
        post_recovery = _run_backup()
        if not post_recovery.get("ok") or post_recovery.get("uploaded_count", 0) < 2:
            raise RuntimeError("Post-recovery encrypted Drive backup was not verified.")
        logging.critical(
            "DB2 emergency aktif; pre/post recovery archives terverifikasi di Drive. DB1 asli tidak diubah: %s",
            primary,
        )
    finally:
        shutil.rmtree(restore_root, ignore_errors=True)


async def supervise_telegram_monitor() -> None:
    """Run Telegram Monitor independently; retry configuration and runtime failures."""
    while True:
        set_bot_runtime_status("Telegram Monitor", "starting", "Menyiapkan Telegram Monitor.")
        try:
            from bot.telegram_monitor import TelegramMonitor, load_settings

            settings = load_settings()
            logging.info(
                "Konfigurasi Telegram Monitor berhasil dimuat. "
                "Memulai monitor..."
            )
            set_bot_runtime_status("Telegram Monitor", "connecting", "Menghubungkan Telegram Monitor.")
            set_bot_runtime_status("Telegram Monitor", "online", "Telegram Monitor berjalan.")
            await TelegramMonitor(settings).run()
            set_bot_runtime_status("Telegram Monitor", "offline", "Telegram Monitor berhenti.")
            logging.warning(
                "Telegram Monitor berhenti tanpa error; mencoba kembali dalam 30 detik."
            )

        except asyncio.CancelledError:
            set_bot_runtime_status("Telegram Monitor", "offline", "Telegram Monitor dihentikan.")
            raise

        except Exception as exc:
            set_bot_runtime_status("Telegram Monitor", "offline", f"Telegram Monitor gagal: {type(exc).__name__}.")
            logging.exception(
                "Telegram Monitor gagal. Empat bot Discord tetap berjalan; "
                "monitor akan dicoba kembali dalam 30 detik."
            )

        await asyncio.sleep(30)


KOTA_FM_RETRY_MAX_SECONDS = 300
KOTA_FM_RETRY_BASE_SECONDS = 5
KOTA_FM_MISSING_CONFIG_RETRY_SECONDS = 60


def kota_fm_enabled() -> bool:
    return os.getenv("KOTA_FM_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on"
    }


def build_kota_fm_environment(environ: dict[str, str] | None = None) -> dict[str, str]:
    """Pass only KOTA FM settings and non-secret runtime essentials to its child."""
    source = os.environ if environ is None else environ
    safe_runtime_keys = {
        "PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMP", "TEMP", "TMPDIR",
        "SYSTEMROOT", "WINDIR", "VIRTUAL_ENV", "PYTHONUNBUFFERED", "PYTHONPATH",
    }
    child_env = {
        key: value
        for key, value in source.items()
        if key in safe_runtime_keys or key.startswith("KOTA_FM_")
    }
    child_env["PYTHONUNBUFFERED"] = "1"
    existing_pythonpath = child_env.get("PYTHONPATH", "")
    child_env["PYTHONPATH"] = (
        str(ROOT) if not existing_pythonpath
        else os.pathsep.join((str(ROOT), existing_pythonpath))
    )
    return child_env


async def wait_for_kota_fm_retry(
    shutdown_event: asyncio.Event,
    delay: int,
) -> None:
    try:
        await asyncio.wait_for(shutdown_event.wait(), timeout=delay)
    except TimeoutError:
        pass


async def stop_kota_fm_process(process: asyncio.subprocess.Process) -> None:
    """Stop the FM child gracefully, then force-kill it if it ignores shutdown."""
    if process.returncode is not None:
        return

    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
    except ProcessLookupError:
        return

    try:
        await asyncio.wait_for(process.wait(), timeout=10)
    except TimeoutError:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        await process.wait()


async def supervise_kota_fm_process(shutdown_event: asyncio.Event) -> None:
    """Run KOTA FM in its own OS process; never share the four-bot event loop."""
    attempt = 0
    module_path = ROOT / "bot" / "kota_fm.py"

    while not shutdown_event.is_set():
        if not kota_fm_enabled():
            set_bot_runtime_status("KOTA FM", "offline", "KOTA FM dinonaktifkan melalui KOTA_FM_ENABLED.")
            logging.info("KOTA FM dinonaktifkan melalui KOTA_FM_ENABLED.")
            return

        if not os.getenv("KOTA_FM_TOKEN", "").strip():
            set_bot_runtime_status("KOTA FM", "offline", "KOTA_FM_TOKEN belum diatur.")
            logging.error(
                "KOTA FM belum dijalankan: KOTA_FM_TOKEN belum diisi. "
                "Empat bot utama tetap berjalan."
            )
            await wait_for_kota_fm_retry(
                shutdown_event, KOTA_FM_MISSING_CONFIG_RETRY_SECONDS
            )
            continue

        if not module_path.is_file():
            logging.info(
                "KOTA FM menunggu bot/kota_fm.py; proses radio belum dibuat. "
                "Empat bot utama tetap berjalan."
            )
            await wait_for_kota_fm_retry(
                shutdown_event, KOTA_FM_MISSING_CONFIG_RETRY_SECONDS
            )
            continue

        started_at = asyncio.get_running_loop().time()
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "bot.kota_fm",
                cwd=str(ROOT),
                env=build_kota_fm_environment(),
                start_new_session=(os.name == "posix"),
            )
            set_bot_runtime_status("KOTA FM", "online", "Proses radio KOTA FM berjalan.")
            logging.info(
                "KOTA FM berjalan sebagai proses terpisah (PID=%s).",
                process.pid,
            )
            return_code = await process.wait()
            set_bot_runtime_status("KOTA FM", "offline", f"Proses KOTA FM berhenti (exit_code={return_code}).")
            logging.warning(
                "Proses KOTA FM berhenti (exit_code=%s). "
                "Bot utama tidak ikut dihentikan.",
                return_code,
            )
        except asyncio.CancelledError:
            set_bot_runtime_status("KOTA FM", "offline", "Proses KOTA FM dihentikan.")
            if process is not None:
                await stop_kota_fm_process(process)
            raise
        except Exception as exc:
            set_bot_runtime_status("KOTA FM", "offline", f"KOTA FM gagal: {type(exc).__name__}.")
            logging.exception(
                "KOTA FM gagal dijalankan; hanya proses KOTA FM yang akan dicoba ulang."
            )

        if shutdown_event.is_set():
            return

        if asyncio.get_running_loop().time() - started_at >= 300:
            attempt = 0
        delay = min(
            KOTA_FM_RETRY_BASE_SECONDS * (2 ** min(attempt, 6)),
            KOTA_FM_RETRY_MAX_SECONDS,
        )
        attempt += 1
        logging.warning("KOTA FM akan dicoba kembali dalam %s detik.", delay)
        await wait_for_kota_fm_retry(shutdown_event, delay)


async def main() -> None:
    start_control_center_api()
    await asyncio.to_thread(prepare_primary_database)
    labels = ("Pak Polisi", "Pak Camat", "AI Manager", "AI Marketing")
    cupid_ready = bool(os.getenv("CUPID_TOKEN", "").strip())
    if cupid_ready:
        labels = (*labels, "Pak Cupid")
    for label in (*labels, "KOTA FM", "Telegram Monitor"):
        set_bot_runtime_status(label, "offline", "Belum dijalankan oleh supervisor.")
    if not cupid_ready:
        set_bot_runtime_status("Pak Cupid", "offline", "CUPID_TOKEN belum diatur.")
    shutdown_event = asyncio.Event()
    tasks = []
    if TEST_MODE:
        if "all" in TEST_BOTS:
            selected_labels = labels
        else:
            unknown_bots = TEST_BOTS - BOT_TEST_NAMES.keys() - {"fm", "radio"}
            if unknown_bots:
                logging.error(
                    "TEST_BOTS berisi nama tidak dikenal: %s. "
                    "Tidak ada bot Discord yang akan login.",
                    ", ".join(sorted(unknown_bots)),
                )
                selected_labels = ()
            else:
                selected_labels = tuple(
                    BOT_TEST_NAMES[name]
                    for name in ("polisi", "camat", "manager", "marketing", "cupid")
                    if name in TEST_BOTS and BOT_TEST_NAMES[name] in labels
                )

        logging.warning(
            "TEST_MODE aktif: bot Discord yang dijalankan: %s. "
            "Bot lain tidak akan login.",
            ", ".join(selected_labels) if selected_labels else "tidak ada",
        )
    else:
        selected_labels = labels

    for label in labels:
        if label not in selected_labels:
            set_bot_runtime_status(label, "offline", "Tidak dijalankan pada konfigurasi TEST_MODE ini.")

    tasks = [
        asyncio.create_task(
            guarded_supervisor(label, shutdown_event),
            name=f"supervisor:{label}",
        )
        for label in selected_labels
    ]

    run_kota_fm = kota_fm_enabled() and (
        not TEST_MODE or bool(TEST_BOTS & {"all", "fm", "radio"})
    )
    if run_kota_fm:
        tasks.append(
            asyncio.create_task(
                supervise_kota_fm_process(shutdown_event),
                name="process-supervisor:kota-fm",
            )
        )

    backup_task = asyncio.create_task(backup_loop(), name="daily-backup")
    telegram_task = asyncio.create_task(
        supervise_telegram_monitor(),
        name="telegram-monitor",
    )
    background_tasks = (backup_task, telegram_task)

    try:
        await asyncio.gather(*tasks, *background_tasks)
    finally:
        shutdown_event.set()
        for task in (*tasks, *background_tasks):
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, *background_tasks, return_exceptions=True)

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