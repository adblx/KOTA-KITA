from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from dotenv import load_dotenv
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)
from ai_workers.camat_find_voice import handle_find_voice_command
from ai_workers.camat_temp_voice import (
    on_temp_voice_state_update,
    cleanup_temp_voice_rooms,
    handle_temp_voice_command,
)
from ai_workers.camat_message import handle_message_command
import discord
from discord.ext import commands

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)

from ai_workers.config import Settings
from ai_workers.database import Database
from ai_workers.role_creation import RoleCreationService
from ai_workers.rank import (
    EXP_DB, award_chat_exp, calculate_level, fetch_rank_badge,
    get_member_points, get_rank_info, handle_boost, handle_leaderboard,
    handle_owner_exp, handle_rank, init_exp_database,
)
from ai_workers.ktp import generate_ktp
from ai_workers.camat_config import (
    KTP_CHANNEL_ID, LEVEL_UP_CHANNEL_ID, OWNER_ID, ROLE_CHANNEL_ID,
    RULES_CHANNEL_ID, SUBS_ROLE_NAME, TEST_CHANNEL_ID, VOICE_CHANNEL_ID,
    WELCOME_CHANNEL_ID, CREATOR_ROLE_NAME,
)
from ai_workers.camat_member import (
    StreamerButton, StreamerQuestion, build_member_dm, send_member_dm,
    send_welcome_announcement, handle_resend_commands, on_member_join,
)
from ai_workers.camat_ktp import (
    init_ktp_database, get_ktp_profile, KTPGenderView,
)
from ai_workers.camat_simulation import SimulasiMemberView
from ai_workers.camat_voice import (
    announce_level_up as _announce_level_up,
    start_voice_points_loop, stop_voice_points_loop, on_voice_state_update,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s"
)

TOKEN = os.getenv("CAMAT_TOKEN", "").strip()
if not TOKEN:
    raise RuntimeError("CAMAT_TOKEN belum diatur di .env.")

if OWNER_ID <= 0:
    raise RuntimeError("DISCORD_OWNER_ID belum diatur di Environment Variables.")

class CamatBot(commands.Bot):

    async def process_commands(self, message):
        # Semua command Pak Camat diproses manual melalui on_message.
        # Cegah discord.py membaca pesan biasa sebagai command otomatis.
        return

    async def setup_hook(self):
        self.add_dynamic_items(StreamerButton)

        init_exp_database()
        init_ktp_database()

        # Camat memakai database approval yang sama dengan AI Manager,
        # tetapi mengeksekusi hanya proposal role melalui handler khusus.
        role_settings = Settings.from_env()
        self.role_creation_service = RoleCreationService(
            self, role_settings, Database(role_settings.database_path)
        )
        await self.role_creation_service.restore_views()


intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.voice_states = True

bot = CamatBot(
    command_prefix="",
    intents=intents
)
@bot.event
async def on_command_error(ctx, error):
    command_name = ctx.command.qualified_name if ctx.command else "unknown"
    logging.error(
        "[CAMAT COMMAND ERROR] Command=%s | ErrorType=%s",
        command_name,
        type(error).__name__,
    )


# ==================================================
# SISTEM POIN VOICE
# ==================================================



async def announce_level_up(member, track):
    await _announce_level_up(bot, member, track)


bot.add_listener(on_voice_state_update)
bot.add_listener(
    on_temp_voice_state_update,
    "on_voice_state_update",
)
bot.add_listener(on_member_join)


async def connect_camat_voice(channel) -> bool:
    for attempt in range(1, 4):
        try:
            voice = channel.guild.voice_client
            if voice and voice.is_connected():
                if voice.channel and voice.channel.id == channel.id:
                    logging.info("Pak Camat sudah terhubung ke voice channel %s.", channel.id)
                    return True
                await voice.move_to(channel)
            else:
                if voice:
                    await voice.disconnect(force=True)
                await channel.connect(
                    self_deaf=True,
                    self_mute=True,
                    reconnect=True,
                )

            logging.info(
                "Pak Camat berhasil masuk voice: %s (ID=%s).",
                channel.name,
                channel.id,
            )
            return True
        except asyncio.CancelledError:
            raise
        except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError):
            logging.exception(
                "Pak Camat gagal masuk voice channel %s (percobaan %s/3).",
                channel.id,
                attempt,
            )
            voice = channel.guild.voice_client
            if voice and not voice.is_connected():
                try:
                    await voice.disconnect(force=True)
                except (discord.ClientException, discord.HTTPException):
                    logging.exception("Pak Camat gagal membersihkan voice client yang terputus.")
            if attempt < 3:
                await asyncio.sleep(5 * attempt)

    return False


@bot.event
async def on_ready():
    print(f"Pak Camat online sebagai {bot.user}")
    from ai_workers.camat_temp_voice import CREATE_CHANNEL_ID
    trigger = bot.get_channel(CREATE_CHANNEL_ID) if CREATE_CHANNEL_ID else None
    if not CREATE_CHANNEL_ID:
        logging.error(
            "[TEMP VOICE] CAMAT_TEMP_VOICE_CREATE_CHANNEL_ID belum diisi. "
            "Fitur Join-to-Create tidak akan membuat room."
        )
    elif trigger is None:
        logging.error(
            "[TEMP VOICE] Channel pemicu ID=%s tidak ditemukan di cache bot. "
            "Periksa ID, guild, dan akses bot.",
            CREATE_CHANNEL_ID,
        )
    elif not isinstance(trigger, discord.VoiceChannel):
        logging.error(
            "[TEMP VOICE] ID pemicu=%s bukan voice channel (type=%s).",
            CREATE_CHANNEL_ID, type(trigger).__name__,
        )
    else:
        logging.info(
            "[TEMP VOICE] Konfigurasi trigger valid: guild=%s channel=%s kategori=%s",
            trigger.guild.id, trigger.id, trigger.category_id,
        )
    await cleanup_temp_voice_rooms(bot)

    if getattr(bot, "role_creation_service", None):
        await bot.role_creation_service.recover_approved()
    start_voice_points_loop(bot, announce_level_up)

    channel = bot.get_channel(VOICE_CHANNEL_ID)
    if channel is None:
        try:
            channel = await bot.fetch_channel(VOICE_CHANNEL_ID)
        except discord.HTTPException:
            logging.exception(
                "Pak Camat gagal menemukan voice channel ID=%s.",
                VOICE_CHANNEL_ID,
            )
            return

    if not isinstance(channel, discord.VoiceChannel):
        logging.error(
            "CAMAT_VOICE_CHANNEL_ID=%s bukan voice channel.",
            VOICE_CHANNEL_ID,
        )
        return

    await connect_camat_voice(channel)


@bot.command(name="tescamat")
@commands.has_permissions(administrator=True)
async def tes_camat(ctx):

    if ctx.channel.id != TEST_CHANNEL_ID:
        return

    guild = ctx.guild

    if guild is None:
        return

    subs_role = discord.utils.get(
        guild.roles,
        name=SUBS_ROLE_NAME
    )

    creator_role = discord.utils.get(
        guild.roles,
        name=CREATOR_ROLE_NAME
    )

    rules_channel = guild.get_channel(
        RULES_CHANNEL_ID
    )

    roles_channel = guild.get_channel(
        ROLE_CHANNEL_ID
    )

    welcome_channel = guild.get_channel(
        WELCOME_CHANNEL_ID
    )

    voice = guild.voice_client

    rules_link = (
        f"https://discord.com/channels/"
        f"{guild.id}/{RULES_CHANNEL_ID}"
    )

    roles_link = (
        f"https://discord.com/channels/"
        f"{guild.id}/{ROLE_CHANNEL_ID}"
    )

    hasil = [
        "**🧪 SIMULASI MEMBER BARU — PAK CAMAT**",
        "",
        "**1. Member bergabung**",
        "✅ ContohMember terdeteksi sebagai anggota baru.",
        "",
        "**2. Pemberian role otomatis**",
        (
            "✅ Role Subs ditemukan."
            if subs_role
            else "❌ Role Subs tidak ditemukan."
        ),
        (
            "✅ Role Konten Kreator ditemukan."
            if creator_role
            else "⚠️ Role Konten Kreator tidak ditemukan."
        ),
        "",
        "**3. Pratinjau DM sambutan**",
        f"👋 Halo **ContohMember**! Selamat datang di **{guild.name}**!",
        f"[Peraturan server]({rules_link})",
        f"[Channel role]({roles_link})",
        (
            "✅ Channel peraturan ditemukan."
            if rules_channel
            else "⚠️ Channel peraturan tidak ditemukan."
        ),
        (
            "✅ Channel role ditemukan."
            if roles_channel
            else "⚠️ Channel role tidak ditemukan."
        ),
        "",
        "**4. Channel sambutan**",
        (
            "✅ Channel sambutan ditemukan."
            if welcome_channel
            else "⚠️ Channel sambutan tidak ditemukan."
        ),
        "",
        "**5. Status voice Pak Camat**",
        (
            f"✅ Terhubung ke **{voice.channel.name}**."
            if voice and voice.is_connected()
            else "⚠️ Belum terhubung."
        ),
        "",
        "⚠️ **MODE SIMULASI**",
        "Tidak ada role yang diberikan, DM yang dikirim, "
        "atau pengumuman asli yang diposting."
    ]

    await ctx.send(
        "\n".join(hasil),
        view=SimulasiMemberView(guild)
    )

@bot.event
async def on_message(message):

    logging.debug(
        "[CAMAT MESSAGE] AuthorID=%s | ChannelID=%s",
        message.author.id,
        message.channel.id,
    )

    if message.author.bot:
        return

    if message.guild is None:
        return

    content = message.content.strip()

    if not content:
        return

    parts = content.split()
    command = parts[0].lower()
    if await handle_temp_voice_command(message, command, parts):
        return
    if await handle_message_command(message, command, content):
        return
    if await handle_find_voice_command(message, command, parts):
        return

    # Owner command untuk membuat role melalui approval.
    if command == "brole":
        role_name = content[len(parts[0]):].strip()
        service = getattr(bot, "role_creation_service", None)
        if service is None:
            await message.reply("Layanan pembuatan role belum siap. Coba lagi setelah Camat online.")
            return
        await service.start(message, role_name)
        return

    # Owner commands untuk mengirim ulang DM/pengumuman member.
    if command in ("ulangdm", "ulangannounce", "ulangsemua"):
        await handle_resend_commands(bot, message, command)
        return

    # Owner commands.

    owner_commands = {
        "addexp",
        "remexp",
        "setexp", "checkexp", "resetexp",
        "addchat", "remchat", "setchat",
        "addvoice", "remvoice", "setvoice"
    }

    if command in owner_commands:

        await handle_owner_exp(
            message, command, parts, OWNER_ID
        )

        return

    # EXP Boost.

    if command == "boost":

        await handle_boost(
            message, parts, OWNER_ID
        )

        return

    # Rank.

    if command == "rank":

        await handle_rank(message)
        return

    # Leaderboard.

    if command in ("leaderboard", "top"):

        await handle_leaderboard(message)
        return

    # Simulasi Pak Camat tanpa tanda seru.

    if command == "tescamat":

        if message.channel.id != TEST_CHANNEL_ID:
            return

        if not message.author.guild_permissions.administrator:
            await message.reply(
                "⛔ Perintah ini khusus administrator."
            )
            return

        ctx = await bot.get_context(message)

        await tes_camat.callback(ctx)
        return
    

    # PENDAFTARAN KTP WARGA
    if command == "buatktp":
        if message.channel.id != KTP_CHANNEL_ID:
            await message.reply(
                "⛔ Perintah `buatktp` hanya bisa digunakan di channel KTP."
            )
            return

        await message.reply(
            "🪪 **PENDAFTARAN KTP WARGA KOTA KITA**\n"
            "Pilih gender untuk melanjutkan pendaftaran.",
            view=KTPGenderView(message.author.id),
        )
        return


    # KTP WARGA
    if command == "ktpku":
        if message.channel.id != KTP_CHANNEL_ID:
            await message.reply(
                "⛔ Perintah `ktpku` hanya bisa digunakan di channel KTP."
            )
            return

        member = message.author

        try:
            async with message.channel.typing():
                # Ambil poin CHAT dan VOICE tanpa memblokir event loop.
                chat_points, voice_points = await asyncio.to_thread(
                    get_member_points,
                    message.guild.id,
                    member.id,
                )

                # Hitung total level dan rank.
                total_points = chat_points + voice_points
                total_level = calculate_level(total_points)[0]
                rank_name, _ = get_rank_info(total_level)

                # Ambil data profil KTP tanpa memblokir event loop.
                profile = await asyncio.to_thread(
                    get_ktp_profile,
                    message.guild.id,
                    member.id,
                )

                # Verifikasi gender Nona berdasarkan role Discord.
                nona_role = discord.utils.get(
                    message.guild.roles,
                    name="Nona",
                )

                gender_verified = bool(
                    profile
                    and profile.get("gender") == "Nona"
                    and nona_role
                    and nona_role in member.roles
                )

                # Ambil avatar dan badge rank.
                avatar_bytes = await member.display_avatar.with_size(256).read()

                badge_bytes = await fetch_rank_badge(
                    total_level,
                    message.guild,
                )

                ktp_image = generate_ktp(
                    member=member,
                    chat_points=chat_points,
                    voice_points=voice_points,
                    avatar_bytes=avatar_bytes,
                    badge_bytes=badge_bytes,
                    calculate_level=calculate_level,
                    rank_name=rank_name,
                    profile=profile,
                    gender_verified=gender_verified,
                )

                await message.channel.send(
                    content=f"🪪 **KTP Warga Kota Kita — {member.mention}**",
                    file=discord.File(
                        ktp_image,
                        filename=f"ktp-{member.id}.png",
                    ),
                )

        except discord.Forbidden:
            await message.reply(
                "⛔ Pak Camat tidak memiliki izin untuk mengambil data atau mengirim KTP."
            )

        except discord.HTTPException:
            logging.exception("Gagal mengambil data Discord untuk KTP.")
            await message.reply(
                "❌ Gagal mengambil data Discord. Coba lagi nanti."
            )

        except Exception:
            logging.exception(
                "Gagal membuat KTP untuk member %s.",
                member.id,
            )
            await message.reply(
                "❌ KTP gagal dibuat. Periksa log Pak Camat."
            )

        return

@tes_camat.error
async def tes_camat_error(ctx, error):

    if isinstance(error, commands.MissingPermissions):

        await ctx.send(
            "⛔ Perintah ini khusus administrator."
        )
        return

    logging.error(
        "Perintah tes Pak Camat gagal: %s",
        type(error).__name__,
    )


async def shutdown():
    """Stop voice worker tasks before replacing this bot instance."""
    await stop_voice_points_loop()
    if not bot.is_closed():
        await bot.close()


# ==================================================
# START BOT
# ==================================================

async def start():

    print("=== PEMERIKSAAN PAK CAMAT ===")
    print("File aktif:", __file__)
    print("Owner ID:", OWNER_ID)
    print("Database Level Warga:", EXP_DB)
    print("CHAT: 5-15 poin/pesan, cooldown 60 detik.")
    print("VOICE: 5 poin setiap 5 menit saat aktif dan tidak deafened.")
    print("Command menggunakan pesan biasa tanpa tanda seru.")

    async with bot:
        await bot.start(TOKEN)
