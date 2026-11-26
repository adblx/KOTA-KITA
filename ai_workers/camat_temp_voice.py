from __future__ import annotations

import asyncio
import logging
import os
import time

import discord
from ai_workers.config import env_int


CREATE_CHANNEL_ID = env_int("CAMAT_TEMP_VOICE_CREATE_CHANNEL_ID", 0, minimum=0)
TEMP_CATEGORY_ID = env_int("CAMAT_TEMP_VOICE_CATEGORY_ID", 0, minimum=0)
TEMP_ROOM_PREFIX = "🔊・"
_GUILD_LOCKS: dict[int, asyncio.Lock] = {}

# Cloudflare/IP-level 429 is not fixed by retrying immediately.
_CREATE_COOLDOWN_UNTIL = 0.0
_CREATE_RATE_LIMIT_HITS = 0
_CREATE_COOLDOWN_BASE = 15 * 60
_CREATE_COOLDOWN_MAX = 12 * 60 * 60


def _guild_lock(guild_id: int) -> asyncio.Lock:
    return _GUILD_LOCKS.setdefault(guild_id, asyncio.Lock())


def _room_owner(channel: discord.VoiceChannel) -> int | None:
    # VoiceChannel in discord.py has no .topic attribute. Identify the owner
    # through a dedicated channel overwrite instead.
    for target, overwrite in channel.overwrites.items():
        if isinstance(target, discord.Role):
            continue
        if overwrite.manage_channels is True:
            return target.id
    return None


def _temp_room_category_id(guild: discord.Guild) -> int | None:
    if TEMP_CATEGORY_ID:
        category = guild.get_channel(TEMP_CATEGORY_ID)
        return category.id if isinstance(category, discord.CategoryChannel) else None
    if not CREATE_CHANNEL_ID:
        return None
    trigger = guild.get_channel(CREATE_CHANNEL_ID)
    return trigger.category_id if isinstance(trigger, discord.VoiceChannel) else None


def _is_temp_room(
    channel: discord.abc.GuildChannel,
    category_id: int | None,
) -> bool:
    # Fail closed: only inspect rooms in the configured Join-to-Create category.
    protected_ids = {CREATE_CHANNEL_ID}
    raw_voice_id = os.getenv("CAMAT_VOICE_CHANNEL_ID", "").strip()
    if raw_voice_id.isdigit():
        protected_ids.add(int(raw_voice_id))
    return (
        bool(CREATE_CHANNEL_ID)
        and isinstance(channel, discord.VoiceChannel)
        and channel.id not in protected_ids
        and category_id is not None
        and channel.category_id == category_id
        and channel.name.startswith(TEMP_ROOM_PREFIX)
        and _room_owner(channel) is not None
    )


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
    """Create Join-to-Create rooms and remove them when they become empty."""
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
                    "Member=%s masuk channel=%s (%s); samakan ID ini dengan channel pemicu.",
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
                    "[TEMP VOICE] Pembuatan room dalam cooldown selama %s detik lagi; "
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
                    "[TEMP VOICE] Kategori tujuan tidak ditemukan/invalid: %s. "
                    "Periksa CAMAT_TEMP_VOICE_CATEGORY_ID.",
                    TEMP_CATEGORY_ID or joined.category_id,
                )
                return

            bot_member = guild.me
            if bot_member is None:
                logging.error("[TEMP VOICE] Member bot tidak tersedia; room tidak dibuat.")
                return
            # Manage Channels is evaluated on the trigger's category because
            # channel overwrites can change the bot's effective permission.
            permission_source = category
            category_permissions = permission_source.permissions_for(bot_member)
            channel_permissions = joined.permissions_for(bot_member)
            missing = []
            if not category_permissions.manage_channels:
                missing.append("manage_channels (kategori trigger)")
            if not category_permissions.manage_roles:
                missing.append("manage_roles (untuk permission overwrite pemilik)")
            if not channel_permissions.move_members:
                missing.append("move_members (channel trigger)")
            if missing:
                logging.error(
                    "[TEMP VOICE] Izin bot belum cukup pada channel pemicu: %s. "
                    "Room tidak dibuat agar tidak meninggalkan room kosong.",
                    ", ".join(missing),
                )
                return

            try:
                # Inherit access from the category. Do not copy trigger-channel
                # overwrites: they may contain role targets the bot cannot manage.
                owner_overwrite = discord.PermissionOverwrite(manage_channels=True)
                room = await guild.create_voice_channel(
                    name=f"{TEMP_ROOM_PREFIX}{member.display_name}'s room"[:100],
                    category=category,
                    bitrate=joined.bitrate,
                    user_limit=0,
                    overwrites={member: owner_overwrite},
                    reason=f"Temporary voice room untuk {member} ({member.id})",
                )
            except discord.Forbidden:
                logging.error(
                    "[TEMP VOICE] Discord menolak pembuatan room: bot=%s roles=%s "
                    "category=%s manage_channels=%s manage_roles=%s trigger=%s "
                    "move_members=%s member=%s",
                    bot_member.id,
                    [(role.name, role.id, role.position) for role in bot_member.roles],
                    category.id,
                    category_permissions.manage_channels,
                    category_permissions.manage_roles,
                    joined.id,
                    channel_permissions.move_members,
                    member.id,
                    exc_info=True,
                )
                return
            except discord.HTTPException as error:
                if error.status == 429:
                    cooldown = _activate_create_cooldown(error)
                    logging.warning(
                        "[TEMP VOICE] Discord/Cloudflare rate limit (429). "
                        "Pembuatan room dihentikan sementara selama %s detik.",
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
                await member.move_to(room, reason="Memindahkan pemilik ke room sementara")
                logging.info(
                    "[TEMP VOICE] Room dibuat: guild=%s channel=%s owner=%s",
                    guild.id, room.id, member.id,
                )
            except (discord.Forbidden, discord.HTTPException):
                logging.exception(
                    "[TEMP VOICE] Room berhasil dibuat tetapi pemindahan member gagal. "
                    "guild=%s room=%s member=%s; room akan dibersihkan.",
                    guild.id, room.id, member.id,
                )
                try:
                    await room.delete(reason="Pembersihan room karena pemilik gagal dipindahkan")
                except discord.NotFound:
                    pass
                except (discord.Forbidden, discord.HTTPException):
                    logging.exception(
                        "[TEMP VOICE] Room yatim %s gagal dihapus setelah pemindahan gagal.",
                        room.id,
                    )
                return

        old_channel = before.channel
        trigger_category_id = _temp_room_category_id(guild)
        if (
            old_channel
            and _is_temp_room(old_channel, trigger_category_id)
            and not old_channel.members
        ):
            try:
                await old_channel.delete(reason="Temporary voice room kosong")
                logging.info(
                    "[TEMP VOICE] Room kosong dihapus: guild=%s channel=%s",
                    guild.id, old_channel.id,
                )
            except discord.NotFound:
                pass
            except (discord.Forbidden, discord.HTTPException):
                logging.exception("[TEMP VOICE] Gagal menghapus room kosong %s", old_channel.id)


async def cleanup_temp_voice_rooms(bot: discord.Client) -> None:
    """Remove empty temporary rooms left behind after a bot restart."""
    for guild in bot.guilds:
        trigger_category_id = _temp_room_category_id(guild)
        if trigger_category_id is None:
            logging.warning(
                "[TEMP VOICE] Cleanup dilewati untuk guild %s: channel pemicu "
                "tidak ditemukan atau belum dikonfigurasi.",
                guild.id,
            )
            continue
        for channel in list(guild.voice_channels):
            if _is_temp_room(channel, trigger_category_id) and not channel.members:
                try:
                    await channel.delete(reason="Membersihkan temporary voice room kosong setelah restart")
                except discord.NotFound:
                    pass
                except (discord.Forbidden, discord.HTTPException):
                    logging.exception("[TEMP VOICE] Gagal membersihkan room %s", channel.id)


async def handle_temp_voice_command(message: discord.Message, command: str, parts: list[str]) -> bool:
    """Handle owner-only room controls. Returns True when command was handled."""
    commands = {"roomnama", "roomlimit", "roomlock", "roomunlock", "roomkick"}
    if command not in commands:
        return False

    if not isinstance(message.author, discord.Member) or not message.guild:
        return True

    voice_state = message.author.voice
    room = voice_state.channel if voice_state else None
    if not isinstance(room, discord.VoiceChannel) or not _is_temp_room(
        room, _temp_room_category_id(message.guild)
    ):
        await message.reply("Kamu harus berada di room voice sementara untuk memakai perintah ini.")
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
                room_name = f"{TEMP_ROOM_PREFIX}{name}"[:100]
                await room.edit(name=room_name, reason="Pemilik mengganti nama temporary room")
                await message.reply(f"Nama room diubah menjadi **{name}**.")

        elif command == "roomlimit":
            if len(parts) != 2 or not parts[1].isdigit() or not 0 <= int(parts[1]) <= 99:
                await message.reply("Format: `roomlimit 0-99` (0 = tanpa batas).")
            else:
                limit = int(parts[1])
                await room.edit(user_limit=limit, reason="Pemilik mengubah batas anggota room")
                await message.reply(f"Batas anggota room diubah menjadi **{'tanpa batas' if limit == 0 else limit}**.")

        elif command in ("roomlock", "roomunlock"):
            overwrite = room.overwrites_for(message.guild.default_role)
            overwrite.connect = command == "roomunlock"
            await room.set_permissions(
                message.guild.default_role,
                overwrite=overwrite,
                reason="Pemilik mengunci atau membuka temporary room",
            )
            await message.reply("Room berhasil **dikunci**." if command == "roomlock" else "Room berhasil **dibuka**.")

        elif command == "roomkick":
            target = message.mentions[0] if message.mentions else None
            if target is None or target.voice is None or target.voice.channel.id != room.id:
                await message.reply("Format: `roomkick @anggota` (anggota harus berada di room yang sama).")
            elif not room.permissions_for(message.guild.me).move_members:
                await message.reply("Pak Camat membutuhkan izin **Move Members** untuk mengeluarkan anggota.")
            else:
                await target.move_to(None, reason=f"Dikeluarkan dari temporary room oleh pemilik {message.author.id}")
                await message.reply(f"{target.mention} dikeluarkan dari room.")

    except discord.Forbidden:
        await message.reply("Pak Camat tidak memiliki izin yang diperlukan untuk mengatur room ini.")
    except discord.HTTPException:
        logging.exception("[TEMP VOICE] Gagal menjalankan %s", command)
        await message.reply("Perintah gagal dijalankan. Periksa log Pak Camat.")

    return True
