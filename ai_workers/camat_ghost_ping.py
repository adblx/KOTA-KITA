from __future__ import annotations

import logging

import discord

from ai_workers.camat_welcome import fill, setting


async def on_ghost_ping_message_delete(message: discord.Message) -> None:
    """Report deleted messages that contained member, role, or everyone pings."""
    if message.guild is None or message.author.bot:
        return

    member_mentions = list(message.mentions)
    role_mentions = list(message.role_mentions)
    everyone_ping = message.mention_everyone

    if not member_mentions and not role_mentions and not everyone_ping:
        return

    targets = []
    targets.extend(f"@{member.display_name}" for member in member_mentions)
    targets.extend(f"@{role.name}" for role in role_mentions)
    if everyone_ping:
        targets.append("@everyone/@here")

    target_text = ", ".join(dict.fromkeys(targets)) or "mention tidak terdeteksi"
    text = await setting("ghost_ping")
    if not text["enabled"]:
        return
    content = fill(
        text["message"],
        pengirim=f"{message.author.mention} ({message.author})",
        target=target_text,
        channel=message.channel.mention,
    )

    try:
        await message.channel.send(
            content,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.Forbidden:
        logging.warning(
            "[GHOST PING] Tidak bisa mengirim peringatan. guild=%s channel=%s",
            message.guild.id,
            message.channel.id,
        )
    except discord.HTTPException:
        logging.exception(
            "[GHOST PING] Gagal mengirim peringatan. message_id=%s",
            message.id,
        )
