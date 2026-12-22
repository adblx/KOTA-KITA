"""Factory for the existing AI Worker Manager bot."""

BOT_METADATA = {"id": "ai_manager", "name": "AI Manager", "icon": None}
import logging
import os
from pathlib import Path
import discord
from discord.ext import commands
from dotenv import load_dotenv

from ai_workers.config import Settings
from ai_workers.database import Database
from bot.voice_presence import join_silent_voice

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
load_dotenv(ENV_FILE, override=False)

class ManagerBot(commands.Bot):
    async def setup_hook(self):
        await self.load_extension("ai_workers.cog")

def create_manager_bot():
    token = (os.getenv("MANAGER_DISCORD_BOT_TOKEN") or os.getenv("DISCORD_BOT_TOKEN", "")).strip()
    if not token:
        raise RuntimeError("MANAGER_DISCORD_BOT_TOKEN belum diatur untuk Bot Manager.")
    intents = discord.Intents.default()
    intents.message_content = True
    bot = ManagerBot(command_prefix="", intents=intents)

    @bot.event
    async def on_ready():
        logging.info("Bot Manager online ✅ sebagai %s (ID: %s)", bot.user, bot.user.id if bot.user else "unknown")
        await join_silent_voice(bot, "Bot Manager")

    @bot.event
    async def on_command_error(ctx, error):
        if isinstance(error, commands.CommandNotFound):
            return
        command_name = ctx.command.qualified_name if ctx.command else "unknown"
        logging.error(
            "[MANAGER COMMAND ERROR] Command=%s | ErrorType=%s",
            command_name,
            type(error).__name__,
        )

    return bot, token
