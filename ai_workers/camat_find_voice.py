
from __future__ import annotations

import discord
from ai_workers.config import env_int


COMMAND_NAME = "apart"
CHANNEL_ID = env_int("CAMAT_FIND_VOICE_CHANNEL_ID", 0, minimum=0)


async def handle_find_voice_command(
    message: discord.Message,
    command: str,
    parts: list[str],
) -> bool:
    if command != COMMAND_NAME:
        return False

    if message.guild is None:
        return True

    if message.channel.id != CHANNEL_ID:
        await message.reply(
            "⛔ Perintah `apart` hanya bisa digunakan di channel Cari Voice."
            ,
            mention_author=False,
        )
        return True

    if not message.mentions:
        await message.reply(
            "Format: `apart @member`",
            mention_author=False,
        )
        return True

    member = message.mentions[0]
    channel = member.voice.channel if member.voice else None

    if channel is None:
        response = (
            f"🔇 **{member.display_name}** "
            "sedang tidak berada di voice channel."
        )
    else:
        response = (
            f"🔊 **{member.display_name}** "
            f"sedang berada di voice **{channel.mention}**"
        )

    await message.reply(response, mention_author=False)
    return True
