from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

import discord

from ai_workers import config
from ai_workers.camat_welcome import fill, setting


_AFK_CACHE: dict[tuple[int, int], str] = {}
_AFK_CACHE_LOADED = False


def _database_path() -> Path:
    path = Path(config.DB_PATH)
    return path if path.is_absolute() else config.PROJECT_ROOT / path


@contextmanager
def _connection():
    path = _database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=15)
    connection.execute("PRAGMA busy_timeout = 15000")
    try:
        with connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS camat_afk (
                    guild_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    since TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, user_id)
                )
                """
            )
            yield connection
    finally:
        connection.close()


def _load_afk_cache() -> None:
    global _AFK_CACHE_LOADED
    if _AFK_CACHE_LOADED:
        return
    with _connection() as connection:
        rows = connection.execute(
            "SELECT guild_id, user_id, reason FROM camat_afk"
        ).fetchall()
    _AFK_CACHE.update(
        {(int(guild_id), int(user_id)): reason for guild_id, user_id, reason in rows}
    )
    _AFK_CACHE_LOADED = True


def _set_afk(guild_id: int, user_id: int, reason: str) -> None:
    with _connection() as connection:
        connection.execute(
            """
            INSERT INTO camat_afk (guild_id, user_id, reason)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                reason = excluded.reason,
                since = CURRENT_TIMESTAMP
            """,
            (str(guild_id), str(user_id), reason),
        )
    _AFK_CACHE[(guild_id, user_id)] = reason


def _get_afk(guild_id: int, user_id: int) -> str | None:
    _load_afk_cache()
    return _AFK_CACHE.get((guild_id, user_id))


def _clear_afk(guild_id: int, user_id: int) -> bool:
    _load_afk_cache()
    if (guild_id, user_id) not in _AFK_CACHE:
        return False
    with _connection() as connection:
        connection.execute(
            "DELETE FROM camat_afk WHERE guild_id = ? AND user_id = ?",
            (str(guild_id), str(user_id)),
        )
    _AFK_CACHE.pop((guild_id, user_id), None)
    return True


async def handle_afk_message(message, command: str, content: str) -> bool:
    """Handle prefix-free AFK status, automatic return, and mention notices."""
    if message.guild is None or message.author.bot:
        return False

    text = await setting("afk")
    if not text["enabled"]:
        return False

    guild_id = message.guild.id
    user_id = message.author.id

    if command == "afk":
        parts = content.split(maxsplit=1)
        reason = parts[1].strip() if len(parts) > 1 else "Tidak ada alasan"
        reason = reason[:300]
        _set_afk(guild_id, user_id, reason)
        await message.reply(
            fill(text["set_message"], nama=message.author.mention, alasan=reason),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
            mention_author=False,
        )
        return True

    if _clear_afk(guild_id, user_id):
        await message.reply(
            fill(text["back_message"], nama=message.author.mention),
            mention_author=False,
        )

    notices = []
    seen = set()
    for member in message.mentions:
        if member.bot or member.id == user_id or member.id in seen:
            continue
        seen.add(member.id)
        reason = _get_afk(guild_id, member.id)
        if reason is not None:
            notices.append(fill(text["notice_message"], nama=member.display_name, alasan=reason))

    if notices:
        await message.reply("\n".join(notices[:5])[:2000], mention_author=False,
                            allowed_mentions=discord.AllowedMentions.none())

    return False
