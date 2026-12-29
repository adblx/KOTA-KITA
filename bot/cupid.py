from __future__ import annotations
BOT_METADATA = {"id": "pak_cupid", "name": "Pak Cupid", "icon": None}

import asyncio
import logging
import os
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)

import discord
from discord.ext import commands

from ai_workers.cupid import CupidButton, ensure_voice, panel_loop

TOKEN = os.getenv("CUPID_TOKEN", "").strip()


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
