"""Backup harian: satu file per sumber data, selalu diganti backup terbaru yang sehat."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from datetime import datetime, time as datetime_time
from pathlib import Path
from zoneinfo import ZoneInfo

from discord.ext import commands, tasks

ROOT = Path(__file__).resolve().parent.parent
WIB = ZoneInfo("Asia/Jakarta")


def _resolve(raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def backup_targets() -> dict[str, Path]:
    """Database SQLite yang dibackup. Path mengikuti .env, default sama dengan kode bot."""
    return {
        "ai_workers": _resolve(
            os.getenv("AI_WORKER_DB_PATH", "data/ai_workers.sqlite3")
        ),
        "camat_exp": _resolve(
            os.getenv("CAMAT_EXP_DB_PATH", "data/camat_exp.sqlite3")
        ),
    }


def json_targets() -> dict[str, Path]:
    """File state Pak Polisi; support json/ and old root-level locations."""
    def state_file(filename: str) -> Path:
        moved = ROOT / "json" / filename
        previous = ROOT / filename
        return moved if moved.exists() or not previous.exists() else previous

    return {
        "polisi_violations": state_file("violations.json"),
        "polisi_pending": state_file("pending_punishments.json"),
    }


def backup_dir() -> Path:
    return _resolve(
        os.getenv("AI_WORKER_DAILY_BACKUP_DIR", "data/backup_harian")
    )


def _sidecars(path: Path) -> list[Path]:
    return [path] + [Path(str(path) + s) for s in ("-wal", "-shm", "-journal")]


def refresh_backup(db_path: Path, backup_path: Path) -> Path:
    """Buat snapshot konsisten (SQLite backup API), periksa, lalu ganti backup lama.

    Backup lama hanya diganti jika snapshot baru lolos integrity_check dan
    berisi tabel. Jika apa pun gagal, backup lama dibiarkan utuh.
    """
    db_path = Path(db_path)
    backup_path = Path(backup_path)
    if not db_path.is_file():
        raise FileNotFoundError(f"Database tidak ditemukan: {db_path}")

    backup_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = backup_path.with_name(backup_path.name + ".tmp")
    for leftover in _sidecars(tmp):
        leftover.unlink(missing_ok=True)

    source = sqlite3.connect(
        f"file:{db_path.resolve()}?mode=ro", uri=True, timeout=15
    )
    target = sqlite3.connect(tmp)
    ok = False
    try:
        source.backup(target)
        # Jadikan satu file mandiri (tanpa -wal/-shm) agar mudah dipulihkan.
        target.execute("PRAGMA journal_mode=DELETE")
        verdict = target.execute("PRAGMA integrity_check").fetchall()
        if verdict != [("ok",)]:
            raise RuntimeError(
                "integrity_check snapshot gagal; backup lama dipertahankan"
            )
        tables = target.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
        ).fetchone()[0]
        if tables == 0:
            raise RuntimeError(
                "Snapshot tidak berisi tabel; backup lama dipertahankan"
            )
        ok = True
    finally:
        target.close()
        source.close()
        if not ok:
            for leftover in _sidecars(tmp):
                leftover.unlink(missing_ok=True)

    for leftover in _sidecars(tmp)[1:]:
        leftover.unlink(missing_ok=True)
    os.replace(tmp, backup_path)
    return backup_path


def refresh_json_backup(src_path: Path, backup_path: Path) -> Path:
    """Salin file JSON jika isinya valid, lalu ganti backup lama secara atomik.

    Polisi menulis file ini lewat file sementara + os.replace, jadi isi yang
    terbaca selalu utuh. Jika JSON tidak valid, backup lama dipertahankan.
    """
    src_path = Path(src_path)
    backup_path = Path(backup_path)
    if not src_path.is_file():
        raise FileNotFoundError(f"File tidak ditemukan: {src_path}")

    data = src_path.read_bytes()
    json.loads(data.decode("utf-8"))  # gagal jika bukan JSON valid

    backup_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = backup_path.with_name(backup_path.name + ".tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, backup_path)
    finally:
        tmp.unlink(missing_ok=True)
    return backup_path


class BackupCog(commands.Cog):
    """Backup otomatis tiap hari 03.00 WIB. Jalankan di satu bot saja."""

    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        self.daily_backup.start()

    async def cog_unload(self):
        self.daily_backup.cancel()

    async def run_backup(self) -> dict[str, str]:
        hasil: dict[str, str] = {}
        pekerjaan = [
            (name, src, backup_dir() / f"{name}.sqlite3", refresh_backup)
            for name, src in backup_targets().items()
        ] + [
            (name, src, backup_dir() / f"{name}.json", refresh_json_backup)
            for name, src in json_targets().items()
        ]
        for name, source, dest, fungsi in pekerjaan:
            if not source.is_file():
                hasil[name] = "dilewati (file belum ada)"
                continue
            try:
                await asyncio.to_thread(fungsi, source, dest)
                hasil[name] = f"OK ({max(1, dest.stat().st_size // 1024)} KB)"
                logging.info("Backup harian berhasil: %s", dest)
            except Exception as exc:
                logging.exception("Backup harian GAGAL untuk %s", name)
                hasil[name] = f"GAGAL: {type(exc).__name__}: {str(exc)[:150]}"
        return hasil

    @tasks.loop(time=datetime_time(hour=3, minute=0, tzinfo=WIB))
    async def daily_backup(self):
        await self.run_backup()

    @daily_backup.before_loop
    async def before_daily_backup(self):
        await self.bot.wait_until_ready()
        logging.info("Jadwal backup aktif: setiap hari pukul 03.00 WIB.")

    @commands.command(name="backup")
    async def backup_now(self, ctx):
        """Owner: jalankan backup sekarang dan tampilkan hasilnya."""
        owner = os.getenv("DISCORD_OWNER_ID", "").strip()
        if not owner or str(ctx.author.id) != owner:
            return await ctx.reply("Khusus Owner.", mention_author=False)

        async with ctx.typing():
            hasil = await self.run_backup()

        waktu = datetime.now(WIB).strftime("%d-%m-%Y %H:%M WIB")
        baris = "\n".join(f"• {nama}: {status}" for nama, status in hasil.items())
        await ctx.reply(
            f"**BACKUP** ({waktu})\n{baris}",
            mention_author=False,
        )
