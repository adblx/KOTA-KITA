from __future__ import annotations
BOT_METADATA = {"id": "pak_cupid", "name": "Pak Cupid", "icon": None}

import asyncio
import base64
import logging
import os
from pathlib import Path

from dotenv import dotenv_values, load_dotenv
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(ENV_FILE, override=False)

import discord
from discord.ext import commands

from ai_workers.cupid import CupidButton, ensure_voice, panel_loop

def clean_token(raw: str) -> str:
    """Buang tanda kutip, spasi, dan awalan "Bot " yang sering ikut tersalin."""
    return raw.strip().strip("\"'").strip().removeprefix("Bot ").strip()


def describe_token(token: str) -> str:
    """Bentuk token tanpa membocorkan isinya, untuk mencari sebab gagal login."""
    parts = token.split(".")
    if len(parts) != 3:
        return (f"panjang={len(token)}, ini BUKAN bentuk token bot (harus 3 bagian dipisah titik). "
                "Salin dari menu Bot, bukan Client Secret/Application ID/Public Key.")
    try:  # bagian pertama hanyalah ID bot, yang memang publik
        owner = base64.urlsafe_b64decode(parts[0] + "=" * (-len(parts[0]) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        owner = ""
    owner = owner if owner.isdigit() else "tidak terbaca (token terpotong/berubah)"
    return f"panjang={len(token)}, ID aplikasi pemilik token={owner}"


def token_report(env_file: Path) -> str:
    raw = os.getenv("CUPID_TOKEN", "")
    lines = env_file.read_text(encoding="utf-8", errors="replace").splitlines() if env_file.is_file() else []
    count = sum(1 for line in lines if line.strip().removeprefix("export ").split("=")[0].strip() == "CUPID_TOKEN")
    saved = dotenv_values(env_file).get("CUPID_TOKEN") if env_file.is_file() else None
    note = ""
    if saved is not None and clean_token(saved) != clean_token(raw):
        note = " PERHATIAN: nilai yang dipakai BEDA dengan isi .env (ada variabel CUPID_TOKEN di panel hosting)."
    return f"{describe_token(clean_token(raw))}; baris CUPID_TOKEN di .env={count}.{note}"


TOKEN = clean_token(os.getenv("CUPID_TOKEN", ""))
logging.warning("Pak Cupid cek token: %s", token_report(ENV_FILE))


class CupidBot(commands.Bot):
    async def setup_hook(self):
        self.add_dynamic_items(CupidButton)
        self.panel_task = asyncio.create_task(self._panels())

    async def _panels(self):
        await self.wait_until_ready()
        await panel_loop(self)

    async def on_voice_state_update(self, member, before, after):
        # Dikeluarkan dari voice: masuk lagi tanpa menunggu pengecekan berikutnya.
        if self.user and member.id == self.user.id and before.channel and after.channel is None:
            await asyncio.sleep(5)
            try:
                await ensure_voice(self)
            except Exception:
                logging.exception("Pak Cupid gagal masuk voice lagi")

    async def close(self):
        task = getattr(self, "panel_task", None)
        if task:
            task.cancel()
        await super().close()


intents = discord.Intents.default()
intents.members = True
bot = CupidBot(command_prefix=commands.when_mentioned, intents=intents)
