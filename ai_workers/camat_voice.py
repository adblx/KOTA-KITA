
from __future__ import annotations

import asyncio
import io
import logging
import time

import discord

from ai_workers.camat_welcome import fill, render
from discord.ext import tasks

from ai_workers.camat_config import LEVEL_UP_CHANNEL_ID
from ai_workers.rank import (
    VOICE_POINT_AMOUNT,
    VOICE_POINT_INTERVAL,
    create_level_card,
    get_exp_connection,
    get_member_points,
    calculate_level,
    remove_voice_timestamp,
    update_voice_timestamp,
)


async def announce_level_up(bot, member, track):
    try:
        from control_center_api import get_feature
        settings, template = await asyncio.to_thread(get_feature, "pak_camat", "levelup")
        if not settings["enabled"]:
            return

        chat_points, voice_points = await asyncio.to_thread(
            get_member_points,
            member.guild.id,
            member.id,
        )

        avatar_bytes = await member.display_avatar.with_size(256).read()

        extension = "png"
        if template:
            image, extension = await asyncio.to_thread(
                render, template, avatar_bytes, member.display_name, "LEVEL UP")
            card = io.BytesIO(image)
        else:
            card = await create_level_card(
                member, chat_points, voice_points, avatar_bytes, track)

        channel = member.guild.get_channel(LEVEL_UP_CHANNEL_ID)

        if channel is None:
            channel = await bot.fetch_channel(LEVEL_UP_CHANNEL_ID)

        if not isinstance(channel, discord.TextChannel):
            logging.error("LEVEL_UP_CHANNEL_ID bukan text channel.")
            return

        await channel.send(
            fill(settings["message"], nama=member.mention, jalur=track.upper()),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
            file=discord.File(
                card,
                filename=f"level-up-{track}-{member.id}.{extension}",
            ),
        )

    except discord.Forbidden:
        logging.error(
            "Pak Camat tidak punya izin mengirim pengumuman level-up."
        )
    except Exception:
        logging.exception(
            "Gagal mengirim pengumuman level-up %s untuk %s",
            track,
            member.id,
        )


def process_voice_member_db(guild_id, user_id, now):
    with get_exp_connection() as conn:
        row = conn.execute(
            """
            SELECT last_award_at
            FROM voice_award_state
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        ).fetchone()

        if row is None:
            conn.execute(
                """
                INSERT INTO voice_award_state (
                    guild_id, user_id, last_award_at
                )
                VALUES (?, ?, ?)
                """,
                (guild_id, user_id, now),
            )
            return False

        elapsed = max(0.0, now - float(row["last_award_at"]))
        intervals = int(elapsed // VOICE_POINT_INTERVAL)

        if intervals <= 0:
            return False

        new_last = (
            float(row["last_award_at"])
            + intervals * VOICE_POINT_INTERVAL
        )

        conn.execute(
            """
            UPDATE voice_award_state
            SET last_award_at = ?
            WHERE guild_id = ? AND user_id = ?
            """,
            (new_last, guild_id, user_id),
        )

        points_row = conn.execute(
            """
            SELECT chat_points, voice_points
            FROM member_points
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        ).fetchone()

        if points_row is None:
            chat_before = 0
            voice_before = 0
        else:
            chat_before = int(points_row["chat_points"])
            voice_before = int(points_row["voice_points"])

        old_level = calculate_level(
            chat_before + voice_before
        )[0]

        voice_after = (
            voice_before + intervals * VOICE_POINT_AMOUNT
        )

        conn.execute(
            """
            INSERT INTO member_points (
                guild_id, user_id, chat_points, voice_points
            )
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                voice_points = excluded.voice_points
            """,
            (
                guild_id,
                user_id,
                chat_before,
                voice_after,
            ),
        )

        new_level = calculate_level(
            chat_before + voice_after
        )[0]

        return new_level > old_level


def cleanup_voice_sessions_db(guild_id, active_ids):
    with get_exp_connection() as conn:
        rows = conn.execute(
            """
            SELECT user_id
            FROM voice_award_state
            WHERE guild_id = ?
            """,
            (guild_id,),
        ).fetchall()

        for row in rows:
            if row["user_id"] not in active_ids:
                conn.execute(
                    """
                    DELETE FROM voice_award_state
                    WHERE guild_id = ? AND user_id = ?
                    """,
                    (guild_id, row["user_id"]),
                )


async def process_voice_points(bot, announce_level_up):
    now = time.time()

    for guild in bot.guilds:
        afk_id = guild.afk_channel.id if guild.afk_channel else None
        active_ids = set()

        for channel in guild.voice_channels:
            for member in channel.members:
                if member.bot:
                    continue

                active_ids.add(member.id)
                voice_state = member.voice

                eligible = bool(
                    voice_state
                    and channel.id != afk_id
                    and not voice_state.self_deaf
                    and not voice_state.deaf
                )

                if not eligible:
                    await asyncio.to_thread(
                        update_voice_timestamp,
                        guild.id,
                        member.id,
                        now,
                    )
                    continue

                level_up = await asyncio.to_thread(
                    process_voice_member_db,
                    guild.id,
                    member.id,
                    now,
                )

                if level_up:
                    await announce_level_up(
                        bot,
                        member,
                        "warga",
                    )

        await asyncio.to_thread(
            cleanup_voice_sessions_db,
            guild.id,
            active_ids,
        )


@tasks.loop(seconds=60)
async def voice_points_loop(bot, announce_level_up):
    try:
        await process_voice_points(bot, announce_level_up)
    except Exception:
        logging.exception(
            "Kesalahan pada proses pemberian poin VOICE."
        )


_voice_start_task = None


def start_voice_points_loop(bot, announce_level_up):
    global _voice_start_task

    if voice_points_loop.is_running():
        return
    if _voice_start_task is not None and not _voice_start_task.done():
        return

    async def start_when_ready():
        await bot.wait_until_ready()

        if not bot.is_closed() and not voice_points_loop.is_running():
            voice_points_loop.start(bot, announce_level_up)

    _voice_start_task = asyncio.create_task(start_when_ready())


async def stop_voice_points_loop():
    global _voice_start_task

    tasks_to_wait = []
    if _voice_start_task is not None:
        if not _voice_start_task.done():
            _voice_start_task.cancel()
        tasks_to_wait.append(_voice_start_task)
        _voice_start_task = None

    loop_task = voice_points_loop.get_task()
    if loop_task is not None:
        voice_points_loop.cancel()
        tasks_to_wait.append(loop_task)

    if tasks_to_wait:
        await asyncio.gather(*tasks_to_wait, return_exceptions=True)


async def on_voice_state_update(member, before, after):
    if member.bot:
        return

    if (
        before.channel != after.channel
        or before.self_deaf != after.self_deaf
        or before.deaf != after.deaf
    ):
        if after.channel is None:
            await asyncio.to_thread(
                remove_voice_timestamp,
                member.guild.id,
                member.id,
            )
        else:
            await asyncio.to_thread(
                update_voice_timestamp,
                member.guild.id,
                member.id,
            )
