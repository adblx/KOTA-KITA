"""Surat dan cari jodoh Pak Cupid."""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import os
import random

import discord
from PIL import Image, ImageOps

from ai_workers import cupid_store as store
from ai_workers.camat_buttons import STAFF_ROLES, is_verifier, name_key
from ai_workers.cupid_settings import render_letter
from ai_workers.camat_welcome import square_icon

PINK = 0xE75480
_NOBODY = discord.AllowedMentions.none()
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_drafts: dict[int, dict] = {}  # profil yang sedang diisi
_forms: dict[int, list] = {}  # pengguna -> pesan form yang masih tampil
_tasks: set = set()
_offline_checks: dict[int, int] = {}  # server -> berapa kali voice terlihat putus


async def feature(name: str):
    from control_center_api import get_feature
    return await asyncio.to_thread(get_feature, "pak_cupid", name)


async def db(function, *args, **kwargs):
    return await asyncio.to_thread(function, *args, **kwargs)


async def reply(interaction, text=None, **kwargs):
    kwargs.setdefault("allowed_mentions", _NOBODY)
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(text, ephemeral=True, **kwargs)


async def decorate(embed, kind: str, suffix: str = "") -> list:
    """Pasang header/footer dari pengaturan. Kembalikan file ikon yang harus ikut dikirim."""
    files = []
    for part in ("header", "footer"):
        values, media = await feature(f"{kind}_{part}")
        text = values["text"] if values["enabled"] else ""
        if part == "footer":
            text = " | ".join(item for item in (text, suffix) if item)
        if not text:
            continue
        icon = None
        if values["enabled"] and media:
            icon = f"attachment://{part}.png"
            files.append(discord.File(io.BytesIO(await asyncio.to_thread(square_icon, media)), filename=f"{part}.png"))
        if part == "header":
            embed.set_author(name=text[:256], icon_url=icon)
        else:
            embed.set_footer(text=text[:2048], icon_url=icon)
    return files


def thread_name(template: str, name: str) -> str:
    return template.replace("{nama}", name)[:100]


def remember_form(interaction) -> None:
    """Catat pesan pribadi berisi form supaya bisa dihapus setelah selesai."""
    _forms.setdefault(interaction.user.id, []).append(interaction)


async def _delete_reply(interaction, delay: float = 0):
    await asyncio.sleep(delay)
    try:
        await interaction.delete_original_response()
    except discord.HTTPException:
        pass  # sudah ditutup pengguna atau kedaluwarsa


async def finish_form(interaction, text: str) -> None:
    """Hapus pesan-pesan form, lalu tampilkan konfirmasi yang hilang sendiri."""
    for old in _forms.pop(interaction.user.id, []):
        await _delete_reply(old)
    await reply(interaction, text)
    task = asyncio.create_task(_delete_reply(interaction, 10))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def is_staff(member, guild) -> bool:
    return is_verifier(member, guild) or any(name_key(role.name) in STAFF_ROLES for role in member.roles)


async def is_adult(member) -> bool:
    """Sudah punya profil jodoh; form profil hanya menerima usia 18 tahun ke atas."""
    profile = await db(store.get_profile, member.id) if member else None
    return bool(profile) and profile["data"]["umur"] >= 18


def button(action, key=0, label="", style=discord.ButtonStyle.secondary, row=None):
    return CupidButton(action, key, label, style, row)


def view(*items, timeout=None):
    result = discord.ui.View(timeout=timeout)
    for item in items:
        result.add_item(item)
    return result


def field(label, component):
    return discord.ui.Label(text=label, component=component)


class Form(discord.ui.Modal):
    def __init__(self, title, fields, submit):
        super().__init__(title=title)
        self.submit = submit
        for label in fields:
            self.add_item(label)

    async def on_submit(self, interaction):
        await self.submit(interaction)


# ---------------------------------------------------------------- surat

def surat_panel():
    return view(button("write", 0, "✍️ Tulis Surat", discord.ButtonStyle.primary))


def letter_view(letter_id):
    return view(button("read", letter_id, "💌 Baca Surat", discord.ButtonStyle.success, 0),
                button("reply", letter_id, "📨 Balas", discord.ButtonStyle.success, 0),
                button("write", 0, "✍️ Tulis Surat", discord.ButtonStyle.primary, 1),
                button("options", letter_id, "⚙️ Opsi", row=1))


def target_name(guild, letter) -> str:
    if letter["hidden_target"]:
        return "Pengirim Rahasia"
    if letter["target_type"] == "everyone":
        return "Semua Warga"
    getter = guild.get_role if letter["target_type"] == "role" else guild.get_member
    target = getter(int(letter["target_id"]))
    return target.display_name if isinstance(target, discord.Member) else getattr(target, "name", "Warga")


def is_target(member, letter) -> bool:
    if letter["target_type"] == "everyone":
        return True
    if letter["target_type"] == "role":
        return any(str(role.id) == letter["target_id"] for role in member.roles)
    return str(member.id) == letter["target_id"]


async def letter_message(guild, letter):
    """(embed, file) pesan surat sesuai status sudah/belum dibuka."""
    design = f"design_{letter['kind']}" + ("_opened" if letter["opened"] else "")
    _, media = await feature(design)
    image, extension = await asyncio.to_thread(render_letter, media, design, target_name(guild, letter))
    sender = guild.get_member(int(letter["sender_id"]))
    author = "Seseorang" if letter["anonymous"] else getattr(sender, "display_name", "Warga")
    if letter["opened"]:
        title = "💝 Surat ini sudah dibaca."
    else:
        title = "🔒 Surat private" if letter["kind"] == "private" else "📜 Surat public"
    embed = discord.Embed(title=title, color=PINK)
    embed.set_image(url=f"attachment://surat.{extension}")
    icons = await decorate(embed, "surat", f"Surat #{letter['id']} • dari {author}")
    return embed, [discord.File(io.BytesIO(image), filename=f"surat.{extension}"), *icons]


async def send_letter(interaction, kind, target_type, target_id, body, anonymous, hidden_target=False):
    guild, sender = interaction.guild, interaction.user
    values, _ = await feature("surat")
    channel = guild.get_channel(int(values["channel"] or 0))
    if not values["enabled"] or channel is None:
        return await reply(interaction, "Fitur surat sedang tidak aktif.")
    if anonymous:
        target = guild.get_member(int(target_id)) if target_type == "user" else None
        if not await is_adult(sender) or (target_type == "user" and not await is_adult(target)):
            return await reply(interaction, "Surat anonim hanya bisa antar member yang punya profil cari jodoh (18+). "
                                            "Kirim ulang dengan nama.")
    letter_id = await db(store.add_letter, guild_id=str(guild.id), sender_id=str(sender.id), kind=kind,
                         target_type=target_type, target_id=str(target_id), body=body,
                         anonymous=int(anonymous), hidden_target=int(hidden_target))
    if letter_id is None:
        return await reply(interaction, "Tag everyone/role hanya bisa sekali dalam 24 jam. Coba lagi nanti.")
    letter = await db(store.get_letter, letter_id)
    name = target_name(guild, letter)
    mentions = _NOBODY
    if hidden_target:
        who = "**Pengirim Rahasia**"
    elif target_type == "everyone":
        who, mentions = "@everyone", discord.AllowedMentions(everyone=True)
    elif target_type == "role":
        who, mentions = f"<@&{target_id}>", discord.AllowedMentions(everyone=False, roles=[discord.Object(int(target_id))])
    else:
        who, mentions = f"<@{target_id}>", discord.AllowedMentions(users=[discord.Object(int(target_id))])
    try:
        embed, files = await letter_message(guild, letter)
        message = await channel.send(f"💌 Surat untuk {who}", embed=embed, files=files,
                                     view=letter_view(letter_id), allowed_mentions=mentions)
    except Exception:
        await db(store.delete_letter, letter_id)
        logging.exception("Gagal mengirim surat")
        return await reply(interaction, "Surat gagal dikirim. Hubungi admin.")
    await db(store.set_letter, letter_id, channel_id=str(channel.id), message_id=str(message.id))
    try:
        await message.create_thread(name=thread_name(values["thread_title"], name))
    except discord.HTTPException:
        pass
    if target_type == "user":
        member = guild.get_member(int(target_id))
        if member:
            try:
                await member.send(f"💌 Kamu mendapat surat: {message.jump_url}")
            except discord.HTTPException:
                pass
    await finish_form(interaction, f"Surat terkirim: {message.jump_url}")


def body_field():
    return field("Isi surat", discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=1500))


def name_field():
    return field("Nama pengirim", discord.ui.Select(options=[
        discord.SelectOption(label="Tampilkan namaku", value="nama", default=True),
        discord.SelectOption(label="Anonim (18+)", value="anonim")]))


def letter_form(kind, submit, to=None):
    body, name = body_field(), name_field()
    who = field("Untuk siapa", discord.ui.UserSelect()) if to else None

    async def done(interaction):
        await interaction.response.defer(ephemeral=True)
        target = who.component.values[0] if who else None
        await submit(interaction, body.component.value, name.component.values[0] == "anonim", target)

    return Form("Surat " + kind.title(), ([who] if who else []) + [body, name], done)


async def choose_kind(interaction):
    async def private(press):
        async def submit(done, body, anonymous, target):
            if target.bot or target.id == done.user.id:
                return await reply(done, "Pilih member lain sebagai penerima.")
            await send_letter(done, "private", "user", target.id, body, anonymous)
        await press.response.send_modal(letter_form("private", submit, to=True))

    async def public(press):
        def ask(target_type, target_id):
            async def open_form(target_press, kind_id=(target_type, target_id)):
                async def submit(done, body, anonymous, _):
                    await send_letter(done, "public", *kind_id, body, anonymous)
                await target_press.response.send_modal(letter_form("public", submit))
            return open_form

        select = discord.ui.MentionableSelect(placeholder="🔍 Cari orang atau role")

        async def picked(select_press):
            target = select.values[0]
            if isinstance(target, discord.Role):
                kind = ("everyone", 0) if target.is_default() else ("role", target.id)
            elif target.bot or target.id == select_press.user.id:
                return await reply(select_press, "Pilih member lain sebagai penerima.")
            else:
                kind = ("user", target.id)
            await ask(*kind)(select_press)

        select.callback = picked
        everyone = discord.ui.Button(label="🌍 Everyone", row=1)
        everyone.callback = ask("everyone", 0)
        cancel = discord.ui.Button(label="✖ Batal", row=1)

        async def close(cancel_press):
            await cancel_press.response.edit_message(content="Dibatalkan.", view=None)

        cancel.callback = close
        await press.response.edit_message(content="Untuk siapa suratmu?", view=view(select, everyone, cancel, timeout=600))

    first = discord.ui.Button(label="🔒 Private", style=discord.ButtonStyle.success)
    second = discord.ui.Button(label="📜 Public", style=discord.ButtonStyle.primary)
    first.callback, second.callback = private, public
    await reply(interaction, "Mau kirim surat apa?", view=view(first, second, timeout=600))
    _forms.pop(interaction.user.id, None)
    remember_form(interaction)


async def read_letter(interaction, letter):
    user = interaction.user
    if letter["kind"] == "private" and not is_target(user, letter):
        return await reply(interaction, "Surat private ini hanya bisa dibaca penerimanya.")
    await interaction.response.defer(ephemeral=True)
    embed = discord.Embed(title=f"💌 Surat #{letter['id']}", description=letter["body"], color=PINK)
    await reply(interaction, embed=embed)
    if not letter["opened"] and is_target(user, letter) and str(user.id) != letter["sender_id"]:
        await db(store.set_letter, letter["id"], opened=1)
        embed, files = await letter_message(interaction.guild, {**letter, "opened": 1})
        try:
            await interaction.message.edit(embed=embed, attachments=files)
        except discord.HTTPException:
            logging.warning("Gambar surat %s gagal diperbarui", letter["id"])


async def reply_letter(interaction, letter):
    if not is_target(interaction.user, letter) or str(interaction.user.id) == letter["sender_id"]:
        return await reply(interaction, "Hanya penerima surat yang bisa membalas.")

    async def submit(done, body, anonymous, _):
        await send_letter(done, "private", "user", letter["sender_id"], body, anonymous,
                          hidden_target=bool(letter["anonymous"]))

    await interaction.response.send_modal(letter_form("balasan", submit))


async def report_letter(interaction, letter):
    if letter["kind"] == "private" and not is_target(interaction.user, letter):
        return await reply(interaction, "Hanya penerima yang bisa melaporkan surat private.")
    values, _ = await feature("surat")
    channel = interaction.guild.get_channel(int(values["report_channel"] or 0))
    if channel is None:
        return await reply(interaction, "Channel laporan belum diatur. Hubungi admin langsung.")
    embed = discord.Embed(title=f"🚩 Surat #{letter['id']} dilaporkan", description=letter["body"], color=0xE04040)
    embed.add_field(name="Pengirim", value=f"<@{letter['sender_id']}> ({letter['sender_id']})")
    embed.add_field(name="Pelapor", value=interaction.user.mention)
    try:
        await channel.send(embed=embed, allowed_mentions=_NOBODY)
    except discord.HTTPException:
        return await reply(interaction, "Laporan gagal dikirim. Hubungi admin langsung.")
    await reply(interaction, "Laporan terkirim ke staf.")


async def delete_letter(interaction, letter):
    if str(interaction.user.id) != letter["sender_id"] and not is_staff(interaction.user, interaction.guild):
        return await reply(interaction, "Hanya pengirim atau staf yang bisa menghapus.")
    await interaction.response.defer(ephemeral=True)
    channel = interaction.guild.get_channel(int(letter["channel_id"] or 0))
    if channel:
        try:
            await channel.get_partial_message(int(letter["message_id"])).delete()
        except discord.HTTPException:
            return await reply(interaction, "Surat gagal dihapus.")
    # Baris tetap disimpan agar masa tunggu 24 jam tidak bisa diakali dengan menghapus.
    await db(store.set_letter, letter["id"], body="(dihapus)", message_id="")
    await reply(interaction, "Surat dihapus.")


# ---------------------------------------------------------------- cari jodoh

def jodoh_panel():
    return view(button("create", 0, "💘 Buat Profil", discord.ButtonStyle.primary, 0),
                button("edit", 0, "✏️ Edit Profil", row=0),
                button("delete", 0, "🗑️ Hapus Profil", row=0),
                button("browse", 0, "👀 Lihat Kandidat", discord.ButtonStyle.primary, 1),
                button("matches", 0, "💞 Match Saya", discord.ButtonStyle.success, 1))


def profile_view(user_id):
    result = jodoh_panel()
    result.add_item(button("like", user_id, "❤️ Like", discord.ButtonStyle.danger, 2))
    return result


def profile_embed(user_id, data, has_photo):
    embed = discord.Embed(title=f"{data['nama']}, {data['umur']} tahun",
                          description=f"<@{user_id}> • {data['gender']} • {data['tujuan']}\n\n> {data['bio']}", color=PINK)
    for key, label in (("domisili", "📍 Domisili"), ("agama", "☪️ Agama"), ("pekerjaan", "💼 Pekerjaan"),
                       ("hobi", "🎮 Hobi"), ("ideal", "💕 Tipe Ideal")):
        if data.get(key):
            embed.add_field(name=label, value=data[key], inline=False)
    if has_photo:
        embed.set_image(url="attachment://foto.jpg")
    return embed


def shrink_photo(data: bytes) -> bytes:
    """Perkecil foto kamera menjadi JPEG maksimal 1280 px agar cepat dipasang."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > 70_000_000:
                raise ValueError("Resolusi foto terlalu besar.")
            image.draft("RGB", (1280, 1280))  # hemat memori untuk JPEG besar
            picture = ImageOps.exif_transpose(image).convert("RGB")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Format tidak dikenali. Pakai JPG atau PNG.") from exc
    picture.thumbnail((1280, 1280))
    output = io.BytesIO()
    picture.save(output, "JPEG", quality=85)
    return output.getvalue()


def photo_file(photo):
    return [discord.File(io.BytesIO(photo), filename="foto.jpg")] if photo else []


def text_field(label, value="", limit=100, required=True, paragraph=False):
    style = discord.TextStyle.paragraph if paragraph else discord.TextStyle.short
    return field(label, discord.ui.TextInput(default=value or None, max_length=limit, required=required, style=style))


def choice_field(label, options, value=""):
    return field(label, discord.ui.Select(options=[
        discord.SelectOption(label=item, default=item == value) for item in options]))


def next_step(label, action):
    item = discord.ui.Button(label=label, style=discord.ButtonStyle.primary)
    item.callback = action
    return view(item, timeout=900)


async def start_profile(interaction):
    old = await db(store.get_profile, interaction.user.id)
    data = old["data"] if old else {}
    name = text_field("Nama panggilan", data.get("nama"), 40)
    age = text_field("Umur", str(data.get("umur", "")), 3)
    gender = choice_field("Gender", ["Perempuan", "Laki-laki"], data.get("gender"))
    goal = choice_field("Tujuan", ["Kenalan Dulu", "Teman Ngobrol", "Cari Pasangan"], data.get("tujuan"))
    bio = text_field("Tentang kamu", data.get("bio"), 300, paragraph=True)

    async def first(done):
        value = age.component.value.strip()
        if not value.isdigit() or not 18 <= int(value) <= 99:
            _drafts.pop(done.user.id, None)
            return await reply(done, "Maaf, cari jodoh hanya untuk usia 18 tahun ke atas.")
        _drafts[done.user.id] = {
            "nama": name.component.value, "umur": int(value), "gender": gender.component.values[0],
            "tujuan": goal.component.values[0], "bio": bio.component.value}
        await reply(done, "Langkah 1 dari 3 selesai.", view=next_step("Lanjut (2/3)", second))
        _forms.pop(done.user.id, None)
        remember_form(done)

    async def second(press):
        home = text_field("Domisili", data.get("domisili"))
        faith = text_field("Agama (boleh dikosongkan)", data.get("agama"), required=False)
        work = text_field("Pekerjaan", data.get("pekerjaan"))
        hobby = text_field("Hobi", data.get("hobi"), 200)
        ideal = text_field("Tipe ideal", data.get("ideal"), 200)

        async def done2(done):
            draft = _drafts.get(done.user.id)
            if draft is None:
                return await reply(done, "Isian kedaluwarsa. Tekan Buat Profil lagi.")
            draft.update(domisili=home.component.value, agama=faith.component.value, pekerjaan=work.component.value,
                         hobi=hobby.component.value, ideal=ideal.component.value)
            await reply(done, "Langkah 2 dari 3 selesai.", view=next_step("Foto (3/3)", third))
            remember_form(done)

        await press.response.send_modal(Form("Profil (2/3)", [home, faith, work, hobby, ideal], done2))

    async def third(press):
        upload = field("Foto profil (boleh dikosongkan)", discord.ui.FileUpload(required=False, max_values=1))

        async def done3(done):
            await done.response.defer(ephemeral=True)
            photo = old["photo"] if old else None
            try:
                if upload.component.values:
                    attachment = upload.component.values[0]
                    if attachment.size > MAX_UPLOAD_BYTES:
                        raise ValueError("Foto maksimal 20 MB.")
                    photo = await asyncio.to_thread(shrink_photo, await attachment.read())
                await publish_profile(done, photo)
            except ValueError as exc:
                await reply(done, f"Foto ditolak: {exc} Tekan Foto (3/3) lagi.")
            except Exception:
                # Tanpa balasan ini Discord akan terus menampilkan loading.
                logging.exception("Profil gagal dipasang")
                await reply(done, "Profil gagal dipasang. Coba lagi atau hubungi admin.")

        await press.response.send_modal(Form("Profil (3/3)", [upload], done3))

    await interaction.response.send_modal(Form("Profil (1/3)", [name, age, gender, goal, bio], first))


async def remove_profile_post(guild, profile):
    if not profile or not profile["message_id"]:
        return
    channel = guild.get_channel(int(profile["channel_id"]))
    if channel:
        for target in (guild.get_thread(int(profile["thread_id"] or 0)),
                       channel.get_partial_message(int(profile["message_id"]))):
            if target:
                try:
                    await target.delete()
                except discord.HTTPException:
                    pass


async def publish_profile(interaction, photo):
    user, guild = interaction.user, interaction.guild
    data = _drafts.pop(user.id, None)
    values, _ = await feature("jodoh")
    channel = guild.get_channel(int(values["channel"] or 0))
    if data is None or channel is None:
        return await reply(interaction, "Profil tidak bisa dipasang. Coba lagi atau hubungi admin.")
    old = await db(store.get_profile, user.id)
    await db(store.save_profile, user.id, data, photo)
    embed = profile_embed(user.id, data, bool(photo))
    icons = await decorate(embed, "jodoh")
    try:
        message = await channel.send(f"<@{user.id}> sedang mencari kenalan 💘",
                                     embed=embed, files=photo_file(photo) + icons,
                                     view=profile_view(user.id), allowed_mentions=_NOBODY)
    except discord.HTTPException:
        return await reply(interaction, "Profil tersimpan tetapi gagal dipasang. Hubungi admin.")
    await remove_profile_post(guild, old)
    thread_id = ""
    try:
        title = thread_name(values["thread_title"], data["nama"])
        thread = await message.create_thread(name=title)
        thread_id = thread.id
        await thread.send(embed=discord.Embed(
            title=title, color=PINK,
            description=f"Ini ruang kenalan <@{user.id}>. Warga 18+ yang tertarik bisa menyapa di sini. Tetap sopan."),
            allowed_mentions=_NOBODY)
    except discord.HTTPException:
        pass
    await db(store.set_profile_message, user.id, channel.id, message.id, thread_id)
    await finish_form(interaction, f"Profil terpasang: {message.jump_url}")


async def like(interaction, target_id):
    user, guild = interaction.user, interaction.guild
    if target_id == user.id:
        return await reply(interaction, "Itu profilmu sendiri.")
    target = guild.get_member(target_id)
    if not await is_adult(target):
        return await reply(interaction, "Profil ini sudah tidak tersedia.")
    await interaction.response.defer(ephemeral=True)
    new, mutual = await db(store.add_like, user.id, target_id)
    if not new:
        return await reply(interaction, "Kamu sudah menyukai profil ini.")
    if mutual:
        for member, other in ((user, target), (target, user)):
            try:
                await member.send(f"💞 Match! Kamu dan **{other.display_name}** saling menyukai.")
            except discord.HTTPException:
                pass
        return await reply(interaction, f"💞 Match dengan {target.mention}!")
    await reply(interaction, "❤️ Like tersimpan.")


async def browse(interaction):
    await interaction.response.defer(ephemeral=True)
    found = []
    for user_id in await db(store.candidates, interaction.user.id):
        member = interaction.guild.get_member(int(user_id))
        if member and await is_adult(member):
            found.append(int(user_id))
    if not found:
        return await reply(interaction, "Belum ada kandidat baru.")
    chosen = random.choice(found)
    profile = await db(store.get_profile, chosen)
    await reply(interaction, embed=profile_embed(chosen, profile["data"], bool(profile["photo"])),
                files=photo_file(profile["photo"]),
                view=view(button("like", chosen, "❤️ Like", discord.ButtonStyle.danger),
                          button("browse", 0, "Berikutnya ▶")))


async def jodoh_action(interaction, action, key):
    values, _ = await feature("jodoh")
    if action == "delete":  # menghapus data sendiri selalu boleh
        await interaction.response.defer(ephemeral=True)
        await remove_profile_post(interaction.guild, await db(store.get_profile, interaction.user.id))
        await db(store.delete_profile, interaction.user.id)
        return await reply(interaction, "Profilmu sudah dihapus.")
    if not values["enabled"]:
        return await reply(interaction, "Cari jodoh sedang tidak aktif.")
    if action not in ("create", "edit") and not await is_adult(interaction.user):
        return await reply(interaction, "Buat profilmu dulu. Cari jodoh hanya untuk usia 18 tahun ke atas.")
    if action in ("create", "edit"):
        await start_profile(interaction)
    elif action == "browse":
        await browse(interaction)
    elif action == "like":
        await like(interaction, key)
    elif action == "matches":
        found = [f"<@{user_id}>" for user_id in await db(store.matches, interaction.user.id)]
        await reply(interaction, "💞 " + ", ".join(found[:50]) if found else "Belum ada match.")


# ---------------------------------------------------------------- tombol

async def handle(interaction, action, key):
    if interaction.guild is None:
        return
    if action == "write":
        return await choose_kind(interaction)
    if action in ("create", "edit", "delete", "browse", "like", "matches"):
        return await jodoh_action(interaction, action, key)
    letter = await db(store.get_letter, key)
    if letter is None or letter["guild_id"] != str(interaction.guild.id) or letter["body"] == "(dihapus)":
        return await reply(interaction, "Surat ini sudah tidak ada.")
    if action == "read":
        await read_letter(interaction, letter)
    elif action == "reply":
        await reply_letter(interaction, letter)
    elif action == "options":
        await reply(interaction, f"Opsi surat #{key}", view=view(
            button("remove", key, "🗑️ Hapus", discord.ButtonStyle.danger),
            button("report", key, "🚩 Laporkan")))
    elif action == "remove":
        await delete_letter(interaction, letter)
    elif action == "report":
        await report_letter(interaction, letter)


class CupidButton(discord.ui.DynamicItem[discord.ui.Button], template=r"kkc:(?P<action>[a-z]+):(?P<key>\d+)"):
    def __init__(self, action, key=0, label="Tombol", style=discord.ButtonStyle.secondary, row=None):
        self.action, self.key = action, int(key)
        super().__init__(discord.ui.Button(label=label or "Tombol", style=style, row=row,
                                           custom_id=f"kkc:{action}:{int(key)}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"], match["key"], item.label, item.style)

    async def callback(self, interaction):
        await handle(interaction, self.action, self.key)


async def ensure_panel(bot, name, factory):
    """Pasang atau perbarui pesan panel sesuai pengaturan."""
    values, _ = await feature(name)
    if not values["enabled"] or not values["channel"]:
        return
    wanted = {"channel": values["channel"], "title": values["title"], "text": values["text"]}
    for part in ("header", "footer"):
        extra, media = await feature(f"{name}_{part}")
        wanted[part] = [extra["enabled"], extra["text"], hashlib.sha256(media or b"").hexdigest()]
    saved = await db(store.get_panel, name)
    if all(saved.get(key) == value for key, value in wanted.items()):
        return
    channel = bot.get_channel(int(values["channel"]))
    if channel is None:
        return
    embed = discord.Embed(title=values["title"], description=values["text"], color=PINK)
    icons = await decorate(embed, name)
    message = None
    if saved.get("channel") == values["channel"]:
        try:
            message = await channel.get_partial_message(int(saved["message"])).edit(
                embed=embed, view=factory(), attachments=icons)
        except discord.NotFound:
            pass
    message = message or await channel.send(embed=embed, view=factory(), files=icons)
    await db(store.set_panel, name, {**wanted, "message": str(message.id)})


async def ensure_voice(bot):
    """Pastikan bot diam di voice channel dari .env."""
    for variable in ("CUPID_VOICE_CHANNEL_ID", "CAMAT_VOICE_CHANNEL_ID", "VOICE_CHANNEL_ID"):
        wanted = "".join(char for char in os.getenv(variable, "") if char.isdigit())
        if wanted:
            break
    if not wanted:
        logging.warning("Pak Cupid voice: CUPID_VOICE_CHANNEL_ID belum diisi di .env.")
        return
    channel = bot.get_channel(int(wanted))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(wanted))
        except discord.HTTPException as exc:
            logging.warning("Pak Cupid voice: channel %s=%s tidak bisa dibuka (%s). Cek ID dan izin Lihat Channel.",
                            variable, wanted, type(exc).__name__)
            return
    if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
        logging.warning("Pak Cupid voice: %s=%s bukan voice channel.", variable, wanted)
        return
    me = channel.guild.me
    if me is not None:
        allowed = channel.permissions_for(me)
        if not (allowed.view_channel and allowed.connect):
            logging.warning("Pak Cupid voice: tidak punya izin Lihat Channel/Hubungkan di %s.", channel.name)
            return
    voice = channel.guild.voice_client
    if voice and voice.is_connected():
        _offline_checks.pop(channel.guild.id, None)
        if voice.channel.id != channel.id:
            await voice.move_to(channel)
        return
    if voice:
        # Beri discord.py kesempatan menyambung sendiri; paksa ulang bila dua kali masih putus.
        _offline_checks[channel.guild.id] = _offline_checks.get(channel.guild.id, 0) + 1
        if _offline_checks[channel.guild.id] < 2:
            return
        await voice.disconnect(force=True)
    _offline_checks.pop(channel.guild.id, None)
    logging.info("Pak Cupid voice: mencoba masuk %s (%s=%s).", channel.name, variable, wanted)
    await channel.connect(self_deaf=True, self_mute=True, timeout=30, reconnect=True)
    logging.info("Pak Cupid masuk voice channel %s.", wanted)


async def panel_loop(bot):
    while not bot.is_closed():
        try:
            await ensure_voice(bot)
        except Exception:
            logging.exception("Pak Cupid gagal masuk voice")
        for name, factory in (("surat", surat_panel), ("jodoh", jodoh_panel)):
            try:
                await ensure_panel(bot, name, factory)
            except Exception:
                logging.exception("Gagal memasang panel %s", name)
        await asyncio.sleep(30)
