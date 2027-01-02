"""Menjalankan permintaan dari aplikasi: buat role dan kirim pesan embed."""
import asyncio
import base64
import io
import logging
import re

import aiohttp
import discord

from ai_workers.camat_buttons import build_view, is_self_service, read_buttons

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
    unknown = [name.strip() for name in re.findall(r"(?<!<)@([^\n,@<\-]{1,30})", description)]
    return "\nTidak dikenali: " + ", ".join(unknown[:6]) if unknown else ""


def _extension(media: bytes) -> str:
    # Tanda tangan file; hasil tulisan neon boleh lebih besar dari batas unggah.
    if media.startswith(b"\x89PNG"):
        return "png"
    if media.startswith(b"GIF8"):
        return "gif"
    if media[8:12] == b"WEBP":
        return "webp"
    return "jpg"


def _requestable_roles(guild):
    return [{"id": str(role.id), "name": role.name, "position": role.position}
            for role in guild.roles if is_self_service(role, guild)]


async def _save_tree(guild, buttons):
    """Simpan tombol beserta tombol lanjutannya; kembalikan nomor simpanannya."""
    from control_center_api import save_buttons

    for button in buttons:
        if button["action"] == "reply":
            button["text"] = _tag_roles(button["text"], guild.roles)
            if button.get("buttons"):
                button["ids"] = await _save_tree(guild, button["buttons"])
    return await asyncio.to_thread(save_buttons, buttons)


async def _new_view(guild, buttons):
    """Simpan isi tombol lalu susun tampilannya."""
    return build_view(buttons, await _save_tree(guild, buttons)) if buttons else None


def _readable_buttons(buttons, role):
    for button in buttons:
        if button["action"] == "reply":
            button["text"] = button["text"].replace(f"<@&{role.id}>", "@" + role.name)
            _readable_buttons(button.get("buttons", []), role)


async def _extras(message, data) -> str:
    """Voting dan thread setelah pesan terkirim; kembalikan catatan bila gagal."""
    notes = ""
    if data.get("voting"):
        try:
            for emoji in ("\u2705", "\u274c"):
                await message.add_reaction(emoji)
        except discord.HTTPException:
            notes += "\nVoting gagal dipasang (cek izin Add Reactions)."
    if data.get("thread_name"):
        try:
            await message.create_thread(name=data["thread_name"])
        except discord.HTTPException:
            notes += "\nThread gagal dibuat (cek izin Create Public Threads)."
    return notes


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


async def _download(url: str) -> bytes:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            return await response.read()


async def _old_image(message) -> bytes | None:
    """Gambar yang sudah ada di pesan, bila tersimpan di Discord."""
    for attachment in message.attachments:
        if (attachment.content_type or "").startswith("image/"):
            return await attachment.read()
    return await _discord_file(message.embeds[0].image.url if message.embeds else None)


async def _discord_file(url) -> bytes | None:
    """Unduh hanya berkas yang disimpan Discord; alamat lain dibiarkan sebagai tautan."""
    if url and re.match(r"https://(cdn\.discordapp\.com|media\.discordapp\.net)/", url):
        return await _download(url)
    return None


async def _find_message(guild, data):
    """(pesan, channel, alasan_gagal). Hanya pesan milik Pak Camat yang boleh diedit."""
    if int(data["guild_id"]) != guild.id:
        return None, None, "Link pesan berasal dari server lain."
    find = getattr(guild, "get_channel_or_thread", guild.get_channel)
    channel = find(int(data["channel_id"]))
    if channel is None:
        return None, None, "Channel pesan tidak ditemukan."
    try:
        message = await channel.fetch_message(int(data["message_id"]))
    except discord.HTTPException:
        return None, None, "Pesan tidak ditemukan atau bot tidak bisa membacanya."
    if message.author.id != guild.me.id:
        return None, None, "Hanya pesan yang dikirim Pak Camat yang bisa diedit."
    return message, channel, ""


async def _load_job(guild, job):
    from control_center_api import finish_load_job

    message, _, error = await _find_message(guild, job["data"])
    if message is None:
        await asyncio.to_thread(finish_load_job, job["id"], error=error)
        return
    embed = message.embeds[0] if message.embeds else None
    text = (embed.description if embed else message.content) or ""
    buttons, foreign = await asyncio.to_thread(read_buttons, message)
    for role in guild.roles:  # tampilkan kembali sebagai "@Nama Role" di aplikasi
        text = text.replace(f"<@&{role.id}>", "@" + role.name)
        _readable_buttons(buttons, role)
    icon_url = embed.footer.icon_url if embed else None
    image = icon = None
    try:
        image = await _old_image(message)
        icon = await _discord_file(icon_url)
    except (aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException):
        logging.warning("Gambar pesan lama tidak bisa diunduh")
    loaded = {
        "embed": embed is not None,
        "buttons": buttons,
        "buttons_locked": foreign,
        "title": (embed.title if embed else "") or "",
        "description": text,
        "color": f"#{embed.color.value:06X}" if embed and embed.color else "#5865F2",
        "footer": (embed.footer.text if embed else "") or "",
        "has_image": image is not None or bool(embed and embed.image.url),
        "has_footer_icon": bool(icon_url),
        "footer_icon": base64.b64encode(icon).decode() if icon else "",
    }
    await asyncio.to_thread(finish_load_job, job["id"], loaded, image)


async def _edit_job(guild, job):
    from control_center_api import finish_embed_job

    data = job["data"]
    message, channel, error = await _find_message(guild, data)
    if message is None:
        await asyncio.to_thread(finish_embed_job, job["id"], error, False)
        return
    description = _tag_roles(data["description"], guild.roles)
    media = job["media"]
    old = message.embeds[0] if message.embeds else None
    try:
        if media is None and data["keep_image"]:
            media = await _old_image(message)
        filename = f"gambar.{_extension(media)}" if media else None
        changes = {"allowed_mentions": discord.AllowedMentions.none()}
        files = [discord.File(io.BytesIO(media), filename=filename)] if media else []
        icon_url = None
        if data["embed"] and data["footer"]:
            icon = base64.b64decode(data.get("footer_icon") or "")
            if not icon and data.get("keep_footer_icon") and old:
                icon_url = old.footer.icon_url
                icon = await _discord_file(icon_url)
            if icon:
                files.append(discord.File(io.BytesIO(icon), filename="ikon.png"))
                icon_url = "attachment://ikon.png"
        # Lampiran lama yang bukan gambar dibiarkan selama tidak ada berkas baru.
        if files or not data["keep_image"] or not message.attachments:
            changes["attachments"] = files
        if data["embed"]:
            embed = old.copy() if old else discord.Embed()
            embed.title = data["title"] or None
            embed.description = description or None
            embed.color = int(data["color"][1:], 16)
            if data["footer"]:
                embed.set_footer(text=data["footer"], icon_url=icon_url)
            else:
                embed.remove_footer()
            if filename:
                embed.set_image(url=f"attachment://{filename}")
            elif not data["keep_image"]:
                embed.set_image(url=None)
            changes["embeds"] = [embed, *message.embeds[1:]]
            if old is None:
                changes["content"] = None
        else:
            changes["embeds"] = []
            changes["content"] = description or None
        # Tombol hanya diganti bila semuanya buatan aplikasi; komponen fitur lain dibiarkan.
        if data.get("buttons") is not None and not (await asyncio.to_thread(read_buttons, message))[1]:
            changes["view"] = await _new_view(guild, data["buttons"])
        await message.edit(**changes)
    except (aiohttp.ClientError, asyncio.TimeoutError, discord.HTTPException) as exc:
        await asyncio.to_thread(finish_embed_job, job["id"],
                                f"Gagal mengedit pesan di #{channel.name} ({type(exc).__name__}).", False)
        return
    await asyncio.to_thread(finish_embed_job, job["id"],
                            f"Pesan di #{channel.name} berhasil diedit." + _tag_report(description))


async def _embed_job(guild, job):
    from control_center_api import finish_embed_job

    data = job["data"]
    if data.get("action") == "load":
        await _load_job(guild, job)
        return
    if data.get("action") == "edit":
        await _edit_job(guild, job)
        return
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
        icon = base64.b64decode(data.get("footer_icon") or "")
        if data["footer"]:
            embed.set_footer(text=data["footer"], icon_url="attachment://ikon.png" if icon else None)
        if filename:
            embed.set_image(url=f"attachment://{filename}")
        if icon:
            extra["files"] = [discord.File(io.BytesIO(icon), filename="ikon.png")]
            if "file" in extra:
                extra["files"].insert(0, extra.pop("file"))
        extra["embed"] = embed
    else:
        extra["content"] = description or None
    # Tag role tampil, tetapi tidak membunyikan notifikasi ke anggotanya.
    extra["allowed_mentions"] = discord.AllowedMentions.none()
    if data.get("buttons"):
        extra["view"] = await _new_view(guild, data["buttons"])
    try:
        message = await channel.send(**extra)
    except discord.HTTPException as exc:
        await asyncio.to_thread(finish_embed_job, job["id"],
                                f"Gagal kirim ke #{channel.name} ({type(exc).__name__}, cek izin bot).", False)
        return
    notes = await _extras(message, data)
    count = len(data.get("buttons") or [])
    sent_with = f" dengan {count} tombol" if count else ""
    follow_ups = sum(len(button.get("buttons", [])) for button in data.get("buttons") or [])
    if follow_ups:
        sent_with += f" dan {follow_ups} tombol lanjutan"
    await asyncio.to_thread(finish_embed_job, job["id"],
                            f"Terkirim ke #{channel.name}{sent_with}." + notes + _tag_report(description))


async def _run(bot, guild_channel_id):
    from control_center_api import claim_embed_job, claim_role_job, publish_channels, publish_roles

    tick = 0
    while not bot.is_closed():
        await asyncio.sleep(2)
        try:
            channel = bot.get_channel(guild_channel_id)
            if channel is None:
                continue
            guild = channel.guild
            if tick % 30 == 0:  # daftar channel disegarkan tiap 1 menit
                await asyncio.to_thread(publish_channels, _sendable_channels(guild), str(guild.id))
                await asyncio.to_thread(publish_roles, _requestable_roles(guild))
            tick += 1
            service = getattr(bot, "role_creation_service", None)
            if service and tick % 5 == 0:  # role yang disetujui lewat aplikasi
                for approval_id in await asyncio.to_thread(service.db.list_approved_role_jobs):
                    await service.execute_approved(approval_id, None)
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
