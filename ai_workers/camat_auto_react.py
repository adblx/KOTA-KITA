from __future__ import annotations

import logging
import re

import discord

from ai_workers.config import (
    CAMAT_ENGLISH_CHANNEL_ID,
    CAMAT_INDONESIAN_CHANNEL_ID,
)


log = logging.getLogger(__name__)

# Satu pesan hanya mendapat satu reaksi: keyword pertama yang cocok.
_REACTION_RULES = (
    (("terima kasih", "makasih", "thanks", "thank you", "thx"), "🙏"),
    (("selamat pagi", "good morning", "pagi"), "☀️"),
    (("selamat malam", "good night", "good evening"), "🌙"),
    (("semangat", "you got this", "good luck", "keep going"), "💪"),
    (("setuju", "aku setuju", "agree", "betul", "benar"), "👍"),
    (("wkwk", "wkwwk", "haha", "hahaha", "lol", "lmao", "ngakak"), "😂"),
    (("sayang", "love you", "i love you"), "❤️"),
)


def get_auto_reaction(content: str) -> str | None:
    """Return one emoji for a recognized keyword, or None."""
    normalized = re.sub(r"\s+", " ", content.casefold()).strip()
    for keywords, emoji in _REACTION_RULES:
        for keyword in keywords:
            pattern = rf"(?<!\w){re.escape(keyword)}(?!\w)"
            if re.search(pattern, normalized):
                return emoji
    return None


async def handle_auto_react(message: discord.Message) -> bool:
    """Add one lightweight keyword-based reaction to a member message."""
    if message.guild is None or message.author.bot or not message.content:
        return False

    allowed_channels = {
        channel_id
        for channel_id in (
            CAMAT_INDONESIAN_CHANNEL_ID,
            CAMAT_ENGLISH_CHANNEL_ID,
        )
        if channel_id > 0
    }
    if message.channel.id not in allowed_channels:
        return False

    emoji = get_auto_reaction(message.content)
    if emoji is None:
        return False

    try:
        await message.add_reaction(emoji)
        return True
    except discord.Forbidden:
        log.warning(
            "[CAMAT AUTO REACT] Tidak punya izin Add Reactions di channel %s.",
            message.channel.id,
        )
    except discord.HTTPException:
        log.exception("[CAMAT AUTO REACT] Gagal menambahkan reaksi.")

    return False
