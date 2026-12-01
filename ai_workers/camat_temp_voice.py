from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
import os
import sqlite3
import time
from pathlib import Path

import discord
from ai_workers import config
from ai_workers.config import env_int


CREATE_CHANNEL_ID = env_int("CAMAT_TEMP_VOICE_CREATE_CHANNEL_ID", 0, minimum=0)
TEMP_CATEGORY_ID = env_int("CAMAT_TEMP_VOICE_CATEGORY_ID", 0, minimum=0)
_GUILD_LOCKS: dict[int, asyncio.Lock] = {}

_CREATE_COOLDOWN_UNTIL = 0.0
_CREATE_RATE_LIMIT_HITS = 0
_CREATE_COOLDOWN_BASE = 15 * 60
_CREATE_COOLDOWN_MAX = 12 * 60 * 60


def _database_path() -> Path:
    path = Path(config.DB_PATH)
    return path if path.is_absolute() else config.PROJECT_ROOT / path


def _connect_registry() -> sqlite3.Connection:
    path = _database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=15)
    connection.execute("PRAGMA busy_timeout = 15000")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS camat_temp_voice_rooms (
            channel_id TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            owner_id TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    return connection

@contextmanager
def _registry_connection():
    connection = _connect_registry()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _register_temp_room(guild_id: int, channel_id: int, owner_id: int) -> None:
    with _registry_connection() as connection:
        connection.execute(
            """
            INSERT INTO camat_temp_voice_rooms (channel_id, guild_id, owner_id)
            VALUES (?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                guild_id = excluded.guild_id,
                owner_id = excluded.owner_id
            """,
            (str(channel_id), str(guild_id), str(owner_id)),
        )


def _get_temp_room_owner(guild_id: int, channel_id: int) -> int | None:
    with _registry_connection() as connection:
        row = connection.execute(
            """
            SELECT owner_id FROM camat_temp_voice_rooms
            WHERE guild_id = ? AND channel_id = ?
            """,
            (str(guild_id), str(channel_id)),
        ).fetchone()
    return int(row[0]) if row else None


def _list_temp_rooms(guild_id: int) -> list[int]:
    with _registry_connection() as connection:
        rows = connection.execute(
            """
            SELECT channel_id FROM camat_temp_voice_rooms
            WHERE guild_id = ?
            """,
            (str(guild_id),),
        ).fetchall()
    return [int(row[0]) for row in rows]


def _delete_temp_room(channel_id: int) -> None:
    with _registry_connection() as connection:
        connection.execute(
            "DELETE FROM camat_temp_voice_rooms WHERE channel_id = ?",
            (str(channel_id),),
        )


def _guild_lock(guild_id: int) -> asyncio.Lock:
    return _GUILD_LOCKS.setdefault(guild_id, asyncio.Lock())


def _room_owner(channel: discord.VoiceChannel) -> int | None:
    return _get_temp_room_owner(channel.guild.id, channel.id)


def _temp_room_category_id(guild: discord.Guild) -> int | None:
    if TEMP_CATEGORY_ID:
        category = guild.get_channel(TEMP_CATEGORY_ID)
        return category.id if isinstance(category, discord.CategoryChannel) else None
    if not CREATE_CHANNEL_ID:
        return None
    trigger = guild.get_channel(CREATE_CHANNEL_ID)
    return trigger.category_id if isinstance(trigger, discord.VoiceChannel) else None


def _is_temp_room(channel: discord.abc.GuildChannel) -> bool:
    return (
        isinstance(channel, discord.VoiceChannel)
        and _get_temp_room_owner(channel.guild.id, channel.id) is not None
    )


def _legacy_room_owner(channel: discord.VoiceChannel) -> int | None:
    for target, overwrite in channel.overwrites.items():
        if not isinstance(target, discord.Role) and overwrite.manage_channels is True:
            return target.id
    return None


def _create_cooldown_remaining() -> int:
    return max(0, int(_CREATE_COOLDOWN_UNTIL - time.monotonic()))


def _activate_create_cooldown(error: discord.HTTPException) -> int:
    global _CREATE_COOLDOWN_UNTIL, _CREATE_RATE_LIMIT_HITS

    retry_after = getattr(error, "retry_after", None)
    if not isinstance(retry_after, (int, float)) or retry_after <= 0:
        _CREATE_RATE_LIMIT_HITS += 1
        retry_after = min(
            _CREATE_COOLDOWN_BASE * (2 ** (_CREATE_RATE_LIMIT_HITS - 1)),
            _CREATE_COOLDOWN_MAX,
        )

    _CREATE_COOLDOWN_UNTIL = time.monotonic() + retry_after
    return int(retry_after)


async def on_temp_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    """Create Join-to-Create rooms and remove registered rooms when empty."""
    if member.bot or member.guild is None:
        return

    guild = member.guild
    async with _guild_lock(guild.id):
        joined = after.channel
        if joined and joined != before.channel:
            if not CREATE_CHANNEL_ID:
                logging.error(
                    "[TEMP VOICE] Trigger belum dikonfigurasi "
                    "(CAMAT_TEMP_VOICE_CREATE_CHANNEL_ID=0/kosong). "
                    "Member=%s masuk channel=%s (%s).",
                    member.id, joined.name, joined.id,
                )
            elif joined.id == CREATE_CHANNEL_ID:
                logging.info(
                    "[TEMP VOICE] Trigger terdeteksi: guild=%s member=%s channel=%s",
                    guild.id, member.id, joined.id,
                )

        if CREATE_CHANNEL_ID and joined and joined.id == CREATE_CHANNEL_ID:
            remaining = _create_cooldown_remaining()
            if remaining:
                logging.warning(
                    "[TEMP VOICE] Pembuatan room cooldown %s detik; "
                    "tidak mengirim permintaan ke Discord.",
                    remaining,
                )
                return

            category = (
                guild.get_channel(TEMP_CATEGORY_ID)
                if TEMP_CATEGORY_ID
                else joined.category
            )
            if not isinstance(category, discord.CategoryChannel):
                logging.error(
                    "[TEMP VOICE] Kategori tujuan tidak ditemukan/invalid: %s.",
                    TEMP_CATEGORY_ID or joined.category_id,
                )
                return

            bot_member = guild.me
            if bot_member is None:
                logging.error("[TEMP VOICE] Member bot tidak tersedia; room tidak dibuat.")
                return

            category_permissions = category.permissions_for(bot_member)
            trigger_permissions = joined.permissions_for(bot_member)
            missing = []
            if not category_permissions.manage_channels:
                missing.append("manage_channels (kategori trigger)")
            if not category_permissions.manage_roles:
                missing.append("manage_roles (permission overwrite pemilik)")
            if not trigger_permissions.move_members:
                missing.append("move_members (channel trigger)")
            if missing:
                logging.error(
                    "[TEMP VOICE] Izin bot belum cukup: %s. Room tidak dibuat.",
                    ", ".join(missing),
                )
                return

            try:
                room = await guild.create_voice_channel(
                    name=f"{member.display_name}'s room"[:100],
                    category=category,
                    bitrate=joined.bitrate,
                    user_limit=0,
                    overwrites={
                        member: discord.PermissionOverwrite(manage_channels=True)
                    },
                    reason=f"Temporary voice room untuk {member} ({member.id})",
                )
            except discord.Forbidden:
                logging.exception(
                    "[TEMP VOICE] Discord menolak pembuatan room. "
                    "guild=%s category=%s trigger=%s member=%s",
                    guild.id, category.id, joined.id, member.id,
                )
                return
            except discord.HTTPException as error:
                if error.status == 429:
                    cooldown = _activate_create_cooldown(error)
                    logging.warning(
                        "[TEMP VOICE] Rate limit 429. Pembuatan room dihentikan "
                        "selama %s detik.",
                        cooldown,
                    )
                else:
                    logging.exception("[TEMP VOICE] Gagal membuat room.")
                return
            else:
                global _CREATE_COOLDOWN_UNTIL, _CREATE_RATE_LIMIT_HITS
                _CREATE_COOLDOWN_UNTIL = 0.0
                _CREATE_RATE_LIMIT_HITS = 0

            try:
                _register_temp_room(guild.id, room.id, member.id)
            except Exception:
                logging.exception(
                    "[TEMP VOICE] Gagal menyimpan ID room %s ke database; "
                    "room akan dihapus agar tidak menjadi room yatim.",
                    room.id,
                )
                try:
                    await room.delete(reason="Registry Temp Voice gagal disimpan")
                except (discord.NotFound, discord.HTTPException, discord.Forbidden):
                    logging.exception(
                        "[TEMP VOICE] Gagal menghapus room %s setelah penyimpanan DB gagal.",
                        room.id,
                    )
                return

            try:
                await member.move_to(room, reason="Memindahkan pemilik ke room sementara")
                logging.info(
                    "[TEMP VOICE] Room dibuat dan diregistrasi: guild=%s channel=%s owner=%s",
                    guild.id, room.id, member.id,
                )
            except (discord.Forbidden, discord.HTTPException):
                logging.exception(
                    "[TEMP VOICE] Room %s berhasil dibuat tetapi pemindahan member gagal.",
                    room.id,
                )
                try:
                    await room.delete(reason="Pemilik gagal dipindahkan ke room sementara")
                except discord.NotFound:
                    _delete_temp_room(room.id)
                except (discord.Forbidden, discord.HTTPException):
                    logging.exception(
                        "[TEMP VOICE] Room yatim %s gagal dihapus; registry dipertahankan.",
                        room.id,
                    )
                else:
                    _delete_temp_room(room.id)
                return

        old_channel = before.channel
        if old_channel and _is_temp_room(old_channel) and not old_channel.members:
            try:
                await old_channel.delete(reason="Temporary voice room kosong")
            except discord.NotFound:
                _delete_temp_room(old_channel.id)
            except (discord.Forbidden, discord.HTTPException):
                logging.exception(
                    "[TEMP VOICE] Gagal menghapus room kosong %s; registry dipertahankan.",
                    old_channel.id,
                )
            else:
                _delete_temp_room(old_channel.id)
                logging.info(
                    "[TEMP VOICE] Room kosong dihapus: guild=%s channel=%s",
                    guild.id, old_channel.id,
                )


async def on_temp_voice_channel_delete(channel: discord.abc.GuildChannel) -> None:
    """Remove the registry row when an administrator deletes a registered room."""
    if isinstance(channel, discord.VoiceChannel):
        _delete_temp_room(channel.id)


async def cleanup_temp_voice_rooms(bot: discord.Client) -> None:
    """Recover registered rooms after restart; never identify rooms by their names."""
    for guild in bot.guilds:
        # Migrate old rooms once using category and owner overwrite. This also
        # catches rooms whose names were manually changed. Exclude permanent rooms.
        category_id = _temp_room_category_id(guild)
        protected_ids = {CREATE_CHANNEL_ID}
        raw_voice_id = os.getenv("CAMAT_VOICE_CHANNEL_ID", "").strip()
        if raw_voice_id.isdigit():
            protected_ids.add(int(raw_voice_id))
        if category_id is not None:
            for channel in guild.voice_channels:
                if (
                    channel.category_id == category_id
                    and channel.id not in protected_ids
                    and _get_temp_room_owner(guild.id, channel.id) is None
                ):
                    owner_id = _legacy_room_owner(channel)
                    if owner_id is not None:
                        _register_temp_room(guild.id, channel.id, owner_id)
                        logging.info(
                            "[TEMP VOICE] Room lama dimigrasikan berdasarkan ID: %s",
                            channel.id,
                        )

        for channel_id in _list_temp_rooms(guild.id):
            channel = guild.get_channel(channel_id)
            if not isinstance(channel, discord.VoiceChannel):
                _delete_temp_room(channel_id)
                logging.info(
                    "[TEMP VOICE] Registry room yang sudah tidak ada dibersihkan: %s",
                    channel_id,
                )
                continue
            if channel.members:
                continue
            try:
                await channel.delete(
                    reason="Membersihkan temporary voice room kosong setelah restart"
                )
            except discord.NotFound:
                _delete_temp_room(channel_id)
            except (discord.Forbidden, discord.HTTPException):
                logging.exception(
                    "[TEMP VOICE] Gagal membersihkan room %s; registry dipertahankan.",
                    channel_id,
                )
            else:
                _delete_temp_room(channel_id)
                logging.info(
                    "[TEMP VOICE] Room kosong setelah restart dihapus: %s",
                    channel_id,
                )


async def handle_temp_voice_command(
    message: discord.Message, command: str, parts: list[str]
) -> bool:
    """Handle owner-only controls for rooms registered by channel ID."""
    commands = {"roomnama", "roomlimit", "roomlock", "roomunlock", "roomkick"}
    if command not in commands:
        return False

    if not isinstance(message.author, discord.Member) or not message.guild:
        return True

    voice_state = message.author.voice
    room = voice_state.channel if voice_state else None
    if not isinstance(room, discord.VoiceChannel) or not _is_temp_room(room):
        await message.reply(
            "Kamu harus berada di room voice sementara untuk memakai perintah ini."
        )
        return True

    if _room_owner(room) != message.author.id:
        await message.reply("Hanya pemilik room yang bisa mengatur room ini.")
        return True

    try:
        if command == "roomnama":
            name = message.content.split(maxsplit=1)[1].strip() if len(parts) > 1 else ""
            if not name:
                await message.reply("Format: `roomnama Nama Room`")
            else:
                await room.edit(
                    name=name[:100],
                    reason="Pemilik mengganti nama temporary room",
                )
                await message.reply(f"Nama room diubah menjadi **{name[:100]}**.")

        elif command == "roomlimit":
            if len(parts) != 2 or not parts[1].isdigit() or not 0 <= int(parts[1]) <= 99:
                await message.reply("Format: `roomlimit 0-99` (0 = tanpa batas).")
            else:
                limit = int(parts[1])
                await room.edit(
                    user_limit=limit,
                    reason="Pemilik mengubah batas anggota room",
                )
                await message.reply(
                    f"Batas anggota room diubah menjadi "
                    f"**{'tanpa batas' if limit == 0 else limit}**."
                )

        elif command in ("roomlock", "roomunlock"):
            overwrite = room.overwrites_for(message.guild.default_role)
            overwrite.connect = command == "roomunlock"
            await room.set_permissions(
                message.guild.default_role,
                overwrite=overwrite,
                reason="Pemilik mengunci atau membuka temporary room",
            )
            await message.reply(
                "Room berhasil **dikunci**."
                if command == "roomlock"
                else "Room berhasil **dibuka**."
            )

        elif command == "roomkick":
            target = message.mentions[0] if message.mentions else None
            if target is None or target.voice is None or target.voice.channel.id != room.id:
                await message.reply(
                    "Format: `roomkick @anggota` "
                    "(anggota harus berada di room yang sama)."
                )
            elif not room.permissions_for(message.guild.me).move_members:
                await message.reply(
                    "Pak Camat membutuhkan izin **Move Members** untuk mengeluarkan anggota."
                )
            else:
                await target.move_to(
                    None,
                    reason=f"Dikeluarkan dari temporary room oleh pemilik {message.author.id}",
                )
                await message.reply(f"{target.mention} dikeluarkan dari room.")

    except discord.Forbidden:
        await message.reply(
            "Pak Camat tidak memiliki izin yang diperlukan untuk mengatur room ini."
        )
    except discord.HTTPException:
        logging.exception("[TEMP VOICE] Gagal menjalankan %s", command)
        await message.reply("Perintah gagal dijalankan. Periksa log Pak Camat.")

    return True
