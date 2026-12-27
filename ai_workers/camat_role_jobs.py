"""Menjalankan permintaan dari aplikasi: buat role dan kirim pesan embed."""
import asyncio
import io
import logging
import re

import discord

_task = None


def _sendable_channels(guild):
    channels = []
    for channel in sorted(guild.text_channels,
                          key=lambda c: (c.category.position if c.category else -1, c.position)):
        allowed = channel.permissions_for(guild.me)
        if allowed.view_channel and allowed.send_messages and allowed.embed_links:
            channels.append({"id": str(channel.id), "name": channel.name,
                             "category": channel.category.name if channel.category else ""})
    return channels


def _tag_roles(text: str, roles) -> str:
    """Ubah "@Nama Role" yang diketik di aplikasi menjadi tag role Discord.

    Spasi boleh berbeda, misalnya "@👨🏻‍💼Wakil" untuk role "👨🏻‍💼 Wakil".
    """
    gap = r"[\s\ufe0f]*"
    named = [(re.sub(gap, "", role.name), role) for role in roles if not role.is_default()]
    for name, role in sorted(named, key=lambda item: len(item[0]), reverse=True):
        if name:
            pattern = "@" + gap + gap.join(map(re.escape, name)) + r"(?!\w)"
            text = re.sub(pattern, f"<@&{role.id}>", text, flags=re.IGNORECASE)
    return text


def _tag_report(description: str) -> str:
    """Ringkasan untuk riwayat di aplikasi: tag yang berhasil dan yang tidak dikenali."""
    if "@" not in description:
        return ""
    report = f"\nRole di-tag: {len(re.findall(r'<@&[0-9]+>', description))}."
    unknown = [name.strip() for name in re.findall(r"(?<!<)@([^\n,@<\-]{1,30})", description)]
    if unknown:
        report += " Tidak dikenali: " + ", ".join(unknown[:6])
    return report


def _extension(media: bytes) -> str:
    # Tanda tangan file; hasil tulisan neon boleh lebih besar dari batas unggah.
    if media.startswith(b"\x89PNG"):
        return "png"
    if media.startswith(b"GIF8"):
        return "gif"
    if media[8:12] == b"WEBP":
        return "webp"
    return "jpg"


async def _role_job(guild, job):
    from control_center_api import finish_role_job

    permissions = discord.Permissions(**{key: True for key in job["permissions"]})
    results = []
    for name in job["names"]:
        if discord.utils.get(guild.roles, name=name):
            results.append(f"{name}: sudah ada")
            continue
        try:
            await guild.create_role(name=name, permissions=permissions,
                                    reason="Dibuat Owner dari Control Center")
            results.append(f"{name}: dibuat")
        except discord.HTTPException as exc:
            results.append(f"{name}: gagal ({type(exc).__name__}, cek izin Manage Roles)")
    await asyncio.to_thread(finish_role_job, job["id"], "\n".join(results))


async def _embed_job(guild, job):
    from control_center_api import finish_embed_job

    data = job["data"]
    channel = guild.get_channel(int(data["channel_id"]))
    if channel is None:
        await asyncio.to_thread(finish_embed_job, job["id"], "Channel tidak ditemukan.", False)
        return
    description = _tag_roles(data["description"], guild.roles)
    extra = {}
    filename = None
    if job["media"]:
        extension = _extension(job["media"])
        filename = f"gambar.{extension}"
        extra["file"] = discord.File(io.BytesIO(job["media"]), filename=filename)
    if data.get("embed", True):
        embed = discord.Embed(title=data["title"] or None, description=description or None,
                              color=int(data["color"][1:], 16))
        if data["footer"]:
            embed.set_footer(text=data["footer"])
        if filename:
            embed.set_image(url=f"attachment://{filename}")
        extra["embed"] = embed
    else:
        extra["content"] = description or None
    # Tag role tampil, tetapi tidak membunyikan notifikasi ke anggotanya.
    extra["allowed_mentions"] = discord.AllowedMentions.none()
    try:
        await channel.send(**extra)
    except discord.HTTPException as exc:
        await asyncio.to_thread(finish_embed_job, job["id"],
                                f"Gagal kirim ke #{channel.name} ({type(exc).__name__}, cek izin bot).", False)
        return
    await asyncio.to_thread(finish_embed_job, job["id"], f"Terkirim ke #{channel.name}." + _tag_report(description))


async def _run(bot, guild_channel_id):
    from control_center_api import claim_embed_job, claim_role_job, publish_channels

    tick = 0
    while not bot.is_closed():
        await asyncio.sleep(5)
        try:
            channel = bot.get_channel(guild_channel_id)
            if channel is None:
                continue
            guild = channel.guild
            if tick % 12 == 0:  # daftar channel disegarkan tiap 1 menit
                await asyncio.to_thread(publish_channels, _sendable_channels(guild))
            tick += 1
            role_job = await asyncio.to_thread(claim_role_job)
            if role_job:
                await _role_job(guild, role_job)
            embed_job = await asyncio.to_thread(claim_embed_job)
            if embed_job:
                await _embed_job(guild, embed_job)
        except Exception:
            logging.exception("Gagal memproses permintaan dari aplikasi")


def start_role_jobs(bot, guild_channel_id):
    global _task
    if _task is None or _task.done():
        _task = asyncio.create_task(_run(bot, guild_channel_id))
