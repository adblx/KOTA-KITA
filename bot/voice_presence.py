"""Connect a bot to the configured voice channel muted and deafened."""
import asyncio
import logging
import os

import discord


async def join_silent_voice(bot: discord.Client, bot_label: str) -> None:
    raw_channel_id = os.getenv("VOICE_CHANNEL_ID", "").strip()
    if not raw_channel_id.isdigit():
        logging.warning("%s: VOICE_CHANNEL_ID belum diisi; tidak masuk voice channel.", bot_label)
        return

    channel_id = int(raw_channel_id)
    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            logging.exception("%s: gagal menemukan VOICE_CHANNEL_ID=%s", bot_label, channel_id)
            return

    if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
        logging.error("%s: ID %s bukan voice/stage channel.", bot_label, channel_id)
        return

    # on_ready can run more than once after a Gateway resume. Avoid reconnecting
    # if this bot is already connected to the requested channel.
    existing = discord.utils.get(bot.voice_clients, guild=channel.guild)
    if existing and existing.is_connected() and existing.channel and existing.channel.id == channel_id:
        logging.info("%s sudah berada di voice channel %s (tetap mute + deafen).", bot_label, channel_id)
        return

    if existing:
        try:
            await existing.disconnect(force=True)
        except (discord.ClientException, discord.HTTPException):
            logging.exception("%s: gagal memutus koneksi voice lama.", bot_label)

    try:
        await channel.connect(self_mute=True, self_deaf=True, reconnect=True)
        logging.info("%s berhasil masuk voice channel %s dengan mute + deafen.", bot_label, channel_id)
    except (discord.ClientException, discord.Forbidden, discord.HTTPException, asyncio.TimeoutError):
        logging.exception("%s: gagal masuk voice channel %s. Periksa izin Connect dan koneksi node.", bot_label, channel_id)
