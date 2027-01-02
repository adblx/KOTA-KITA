from __future__ import annotations

import asyncio
import io
import logging
import discord
from discord.ui import DynamicItem

from ai_workers.camat_config import (
    ROLE_CHANNEL_ID, RULES_CHANNEL_ID, WELCOME_CHANNEL_ID, OWNER_ID,
)
from ai_workers import camat_welcome
from control_center_api import get_feature


async def _setting(feature):
    return await asyncio.to_thread(get_feature, "pak_camat", feature)

async def process_streamer_answer(interaction, answer, member_id, guild_id):
    if interaction.user.id != member_id:
        await interaction.response.send_message(
            "Tombol ini bukan untuk akunmu.", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    # Guild ID disimpan langsung pada custom_id tombol, sehingga proses DM
    # tidak perlu menebak server melalui interaction.guild (yang bernilai None).
    guild = interaction.client.get_guild(guild_id)
    if guild is None:
        await interaction.followup.send(
            "Server tidak ditemukan. Pastikan bot masih berada di server tersebut.",
            ephemeral=True
        )
        return

    member = guild.get_member(member_id)
    if member is None:
        try:
            member = await guild.fetch_member(member_id)
        except discord.NotFound:
            await interaction.followup.send(
                "Data member tidak ditemukan. Pastikan kamu masih menjadi anggota server.",
                ephemeral=True
            )
            return
        except discord.Forbidden:
            await interaction.followup.send(
                "Bot tidak memiliki izin mengambil data member.", ephemeral=True
            )
            return
        except discord.HTTPException:
            logging.exception("Gagal mengambil data member dari Discord.")
            await interaction.followup.send(
                "Gagal mengambil data member. Coba lagi nanti.", ephemeral=True
            )
            return

    if interaction.message:
        try:
            await interaction.message.edit(view=None)
        except discord.HTTPException:
            logging.exception("Gagal menonaktifkan tombol streamer.")

    result = "Administrasi selesai."
    if answer == "yes":
        role_values, _ = await _setting("roles")
        creator_role = discord.utils.get(guild.roles, name=role_values["creator_role"])
        if creator_role is None:
            result = "Role Konten Kreator tidak ditemukan. Hubungi administrator."
        elif creator_role in member.roles:
            result = "Kamu sudah memiliki role Konten Kreator."
        else:
            try:
                await member.add_roles(
                    creator_role, reason="Member menyatakan dirinya streamer"
                )
                result = "Role Konten Kreator berhasil diberikan."
            except discord.Forbidden:
                result = "Bot tidak memiliki izin memberikan role Konten Kreator."
            except discord.HTTPException:
                logging.exception("Gagal memberikan role Konten Kreator.")
                result = "Gagal memberikan role Konten Kreator."

    await interaction.followup.send(result, ephemeral=True)


class StreamerButton(
    DynamicItem[discord.ui.Button],
    template=r"camat:streamer:(?P<answer>yes|no):(?P<user_id>[0-9]+):(?P<guild_id>[0-9]+)"
):
    def __init__(self, answer: str, user_id: int, guild_id: int):
        self.answer = answer
        self.user_id = user_id
        self.guild_id = guild_id
        label = "Ya, saya streamer" if answer == "yes" else "Tidak"
        button = discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.success if answer == "yes" else discord.ButtonStyle.secondary,
            custom_id=f"camat:streamer:{answer}:{user_id}:{guild_id}"
        )
        super().__init__(button)

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(
            answer=match["answer"],
            user_id=int(match["user_id"]),
            guild_id=int(match["guild_id"])
        )

    async def callback(self, interaction):
        await process_streamer_answer(
            interaction, self.answer, self.user_id, self.guild_id
        )


class StreamerQuestion(discord.ui.View):
    def __init__(self, member_id, guild_id):
        super().__init__(timeout=None)
        self.add_item(StreamerButton("yes", member_id, guild_id))
        self.add_item(StreamerButton("no", member_id, guild_id))

def build_member_dm(member, template=None):
    guild = member.guild
    if template is None:
        template = get_feature("pak_camat", "dm")[0]["message"]
    return camat_welcome.fill(
        template,
        nama=member.display_name,
        server=guild.name,
        peraturan=f"https://discord.com/channels/{guild.id}/{RULES_CHANNEL_ID}",
        role=f"https://discord.com/channels/{guild.id}/{ROLE_CHANNEL_ID}",
    )


async def send_member_dm(member):
    values, _ = await _setting("dm")
    await member.send(
        build_member_dm(member, values["message"]),
        view=StreamerQuestion(member.id, member.guild.id)
    )


async def send_welcome_announcement(bot, member):
    guild = member.guild
    values, media = await _setting("welcome")
    channel = guild.get_channel(WELCOME_CHANNEL_ID)
    if channel is None:
        try:
            channel = await (bot or guild).fetch_channel(WELCOME_CHANNEL_ID)
        except discord.HTTPException:
            channel = None

    if not isinstance(channel, discord.TextChannel):
        raise RuntimeError("Channel sambutan tidak ditemukan atau bukan text channel.")

    template = values["message"]
    if "{nama}" not in template:
        template += " {nama}"
    options = {"allowed_mentions": discord.AllowedMentions(everyone=False, roles=False, users=True)}
    if media:
        try:
            avatar = await member.display_avatar.with_size(256).read()
            image, extension = await asyncio.to_thread(
                camat_welcome.render, media, avatar, member.display_name)
            options["file"] = discord.File(io.BytesIO(image), filename=f"welcome.{extension}")
        except Exception:
            logging.exception("Gambar sambutan gagal dibuat; mengirim teks saja.")

    await channel.send(
        camat_welcome.fill(template, nama=member.mention, server=guild.name), **options
    )


async def on_member_join(member):
    if member.bot:
        return

    role_values, _ = await _setting("roles")
    subs_role = discord.utils.get(member.guild.roles, name=role_values["subs_role"])
    if subs_role is None:
        logging.error("Role Subs tidak ditemukan.")
    else:
        try:
            await member.add_roles(subs_role, reason="Administrasi member baru")
        except discord.Forbidden:
            logging.error("Tidak dapat memberikan role Subs.")
        except discord.HTTPException:
            logging.exception("Gagal memberikan role Subs.")

    if (await _setting("welcome"))[0]["enabled"]:
        try:
            await send_welcome_announcement(None, member)
        except (discord.HTTPException, RuntimeError):
            logging.exception("Gagal mengirim pengumuman member baru.")

    if not (await _setting("dm"))[0]["enabled"]:
        return
    try:
        await send_member_dm(member)
        logging.info("Panduan administrasi dikirim ke %s.", member)
    except discord.Forbidden:
        logging.warning("DM tidak dapat dikirim ke %s.", member)
    except discord.HTTPException:
        logging.exception("Gagal mengirim DM ke %s.", member)


async def on_member_remove(member):
    if member.bot:
        return
    values, media = await camat_welcome.setting_with_media("goodbye")
    if not values["enabled"]:
        return
    channel = member.guild.get_channel(WELCOME_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel):
        logging.error("Channel perpisahan tidak ditemukan.")
        return
    template = values["message"]
    if "{nama}" not in template:
        template += " {nama}"
    options = {"allowed_mentions": discord.AllowedMentions.none()}
    if media:
        try:
            avatar = await member.display_avatar.with_size(256).read()
            image, extension = await asyncio.to_thread(
                camat_welcome.render, media, avatar, member.display_name, "GOODBYE")
            options["file"] = discord.File(io.BytesIO(image), filename=f"goodbye.{extension}")
        except Exception:
            logging.exception("Gambar perpisahan gagal dibuat; mengirim teks saja.")
    try:
        await channel.send(camat_welcome.fill(
            template, nama=f"**{discord.utils.escape_markdown(member.display_name)}**",
            server=member.guild.name), **options)
    except discord.HTTPException:
        logging.exception("Gagal mengirim pesan perpisahan.")


async def handle_resend_commands(bot, message, command):
    if message.author.id != OWNER_ID:
        await message.reply("⛔ Perintah ini khusus Owner server.")
        return

    if not message.mentions:
        await message.reply(f"Format: `{command} @member`")
        return

    member = message.mentions[0]
    if member.bot:
        await message.reply("Perintah ini tidak bisa digunakan untuk akun bot.")
        return

    # Pastikan target benar-benar anggota server tempat command dikirim.
    guild_member = message.guild.get_member(member.id)
    if guild_member is None:
        try:
            guild_member = await message.guild.fetch_member(member.id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            await message.reply("Data member tidak ditemukan di server ini.")
            return

    results = []
    if command in ("ulangdm", "ulangsemua"):
        try:
            await send_member_dm(guild_member)
            results.append("✅ DM panduan berhasil dikirim.")
        except discord.Forbidden:
            results.append("❌ DM gagal: member menutup DM atau bot diblokir.")
        except discord.HTTPException:
            logging.exception("Gagal mengirim ulang DM member.")
            results.append("❌ DM gagal dikirim karena kesalahan Discord.")

    if command in ("ulangannounce", "ulangsemua"):
        try:
            await send_welcome_announcement(bot, guild_member)
            results.append("✅ Pengumuman sambutan berhasil dikirim.")
        except discord.Forbidden:
            results.append("❌ Pengumuman gagal: bot tidak punya izin mengirim pesan.")
        except (discord.HTTPException, RuntimeError):
            logging.exception("Gagal mengirim ulang pengumuman member.")
            results.append("❌ Pengumuman gagal dikirim. Periksa channel dan izin bot.")

    await message.reply("**Hasil pengiriman ulang:**\n" + "\n".join(results))
