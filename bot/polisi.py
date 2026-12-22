
BOT_METADATA = {"id": "pak_polisi", "name": "Pak Polisi", "icon": None}

# polisi.py

import os
import json
import base64
import asyncio
import datetime
import logging
from pathlib import Path

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

from ai_workers import polisi_storage

# Folder utama Kota Kita. Semua credential dan ID Discord dibaca dari .env.
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env", override=False)

def required_id(name: str) -> int:
    value = os.getenv(name, "").strip()
    if not value.isdigit():
        raise RuntimeError(f"{name} wajib diisi dengan Discord ID angka di .env.")
    return int(value)


def required_ids(name: str) -> tuple[int, ...]:
    value = os.getenv(name, "").strip()
    parts = [part.strip() for part in value.split(",")]
    if not value or any(not part.isdigit() for part in parts):
        raise RuntimeError(
            f"{name} wajib berisi satu atau lebih Discord ID angka, dipisahkan koma."
        )
    return tuple(dict.fromkeys(int(part) for part in parts))


VOICE_CHANNEL_ID = required_id("POLISI_VOICE_CHANNEL_ID")
TEST_CHANNEL_ID = required_id("POLISI_TEST_CHANNEL_ID")
POLICE_CHANNEL_IDS = required_ids("POLISI_CHANNEL_ID")
JAIL_CHANNEL_ID = required_id("POLISI_JAIL_CHANNEL_ID")
ANNOUNCE_CHANNEL_ID = required_id("POLISI_ANNOUNCE_CHANNEL_ID")

JSON_DIR = BASE_DIR / "json"


def legacy_state_file(filename: str) -> Path:
    """Prefer the organized JSON folder while preserving old deployments."""
    moved = JSON_DIR / filename
    previous = BASE_DIR / filename
    return moved if moved.exists() or not previous.exists() else previous


VIOLATIONS_FILE = legacy_state_file("violations.json")
PENDING_FILE = legacy_state_file("pending_punishments.json")  # one-time migration source
POLISI_DB_PATH = Path(os.getenv("POLISI_DB_PATH", "data/polisi.sqlite3"))
if not POLISI_DB_PATH.is_absolute():
    POLISI_DB_PATH = BASE_DIR / POLISI_DB_PATH

TOKEN = os.getenv("POLISI_TOKEN", "").strip()
if not TOKEN:
    raise RuntimeError("POLISI_TOKEN belum diatur di .env.")

try:
    encoded_keywords = os.getenv("POLISI_KEYWORDS_B64", "").strip()
    if encoded_keywords:
        decoded_keywords = base64.b64decode(encoded_keywords, validate=True).decode("utf-8")
        KEYWORDS = json.loads(decoded_keywords)
    else:
        KEYWORDS = json.loads(os.getenv("POLISI_KEYWORDS_JSON", "{}"))
except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
    raise RuntimeError("POLISI_KEYWORDS_B64/POLISI_KEYWORDS_JSON tidak valid.") from exc
if not isinstance(KEYWORDS, dict):
    raise RuntimeError("Konfigurasi keyword Polisi harus berupa objek JSON.")

try:
    user_violations, pending_punishments = polisi_storage.load_state(
        POLISI_DB_PATH, VIOLATIONS_FILE, PENDING_FILE
    )
except Exception as exc:
    raise RuntimeError(
        "Data Pak Polisi gagal dimuat/migrasi; bot dihentikan agar data tidak hilang."
    ) from exc


def save_violations():
    polisi_storage.save_violations(POLISI_DB_PATH, user_violations)


def save_pending():
    polisi_storage.save_pending(POLISI_DB_PATH, pending_punishments)


def get_total_points(user_id):
    return sum(
        v.get("points", 0)
        for v in user_violations.get(str(user_id), [])
    )


def get_punishment(points):
    if points == 1:
        return "warning", None
    if points == 2:
        return "timeout", 3600
    if points == 3:
        return "timeout", 86400
    if points == 4:
        return "kick", None
    if points == 5:
        return "tempban", 604800
    if points >= 6:
        return "ban", None
    return None, None


intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.message_content = True
intents.messages = True
intents.moderation = True

bot = commands.Bot(command_prefix="", intents=intents)
bot.last_messages = {}


@tasks.loop(hours=24)
async def cleanup_violations():
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    cutoff = 365 * 24 * 3600
    changed = False

    for uid in list(user_violations):
        old = user_violations[uid]
        new = [
            v for v in old
            if now - v.get("timestamp", now) < cutoff
        ]

        if new != old:
            user_violations[uid] = new
            changed = True

        if not new:
            user_violations.pop(uid, None)
            changed = True

    if changed:
        save_violations()


@cleanup_violations.before_loop
async def before_cleanup():
    await bot.wait_until_ready()


@tasks.loop(seconds=30)
async def process_pending_punishments():
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()

    for item in pending_punishments.copy():
        if item["expires_at"] > now:
            continue

        guild = bot.get_guild(item["guild_id"])
        if guild is None:
            continue

        try:
            if item["action"] == "unban":
                await guild.unban(
                    discord.Object(id=item["user_id"]),
                    reason="Masa temporary ban berakhir"
                )

            elif item["action"] == "unjail":
                member = guild.get_member(item["user_id"])
                if member is None:
                    try:
                        member = await guild.fetch_member(item["user_id"])
                    except discord.NotFound:
                        member = None

                role = guild.get_role(item["role_id"])
                if member and role:
                    await member.remove_roles(
                        role,
                        reason="Masa hukuman penjara berakhir"
                    )

                # Persist completion before the non-critical announcement.
                pending_punishments.remove(item)
                save_pending()
                jail = guild.get_channel(JAIL_CHANNEL_ID)
                if member and jail:
                    await jail.send(
                        f"{member.mention} telah bebas dari penjara."
                    )
                continue

            pending_punishments.remove(item)
            save_pending()

        except discord.NotFound:
            pending_punishments.remove(item)
            save_pending()
        except discord.Forbidden:
            logging.error("Izin tidak cukup untuk menyelesaikan hukuman.")
        except discord.HTTPException as e:
            logging.error("Gagal menyelesaikan hukuman: %s", e)


@process_pending_punishments.before_loop
async def before_pending():
    await bot.wait_until_ready()


async def ensure_police_voice():
    channel = bot.get_channel(VOICE_CHANNEL_ID)

    if channel is None:
        channel = await bot.fetch_channel(VOICE_CHANNEL_ID)

    if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
        logging.error("POLISI_VOICE_CHANNEL_ID bukan voice/stage channel.")
        return

    voice = channel.guild.voice_client

    if voice and voice.is_connected():
        if voice.channel and voice.channel.id == channel.id:
            return

        await voice.move_to(channel)
        logging.info("Pak Polisi pindah ke voice channel %s.", channel.name)
        return

    if voice:
        await voice.disconnect(force=True)

    await channel.connect(
        self_deaf=True,
        self_mute=True,
        reconnect=True
    )

    logging.info("Pak Polisi berhasil reconnect ke %s.", channel.name)


@tasks.loop(seconds=30)
async def maintain_police_voice():
    try:
        await ensure_police_voice()
    except (discord.DiscordException, asyncio.TimeoutError, OSError):
        logging.exception("Gagal memeriksa/reconnect voice Pak Polisi.")


@maintain_police_voice.before_loop
async def before_maintain_police_voice():
    await bot.wait_until_ready()

@bot.event
async def on_ready():
    print(f"Pak Polisi online sebagai {bot.user}")

    if not cleanup_violations.is_running():
        cleanup_violations.start()

    if not process_pending_punishments.is_running():
        process_pending_punishments.start()

    # Lakukan koneksi awal sebelum loop pemeliharaan dimulai.
    # Saat reconnect berikutnya, loop yang sudah berjalan menangani pemulihan,
    # sehingga on_ready tidak bersaing dengan loop untuk koneksi voice yang sama.
    if not maintain_police_voice.is_running():
        try:
            await ensure_police_voice()
        except (discord.DiscordException, asyncio.TimeoutError, OSError):
            logging.exception("Gagal melakukan koneksi awal voice Pak Polisi.")

        maintain_police_voice.start()


@bot.event
async def on_message(message):
    if message.author.bot or message.guild is None:
        return

    uid = str(message.author.id)
    content = message.content.lower()
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    key = f"{message.guild.id}:{uid}"

    previous = bot.last_messages.get(key)

    if previous:
        last_content, last_time = previous
        if last_content == content and now - last_time < 5:
            await handle_violation(
                message, "kamu mengirim pesan spam", 3
            )
            return

    bot.last_messages[key] = (content, now)

    is_server_owner = message.author.id == message.guild.owner_id

    for keyword, points in KEYWORDS.items():
        # Grup link pada POLISI_KEYWORDS_B64 memakai pola domain ber-escape (\.).
        # Owner melewati grup link saja; spam dan keyword moderasi lain tetap aktif.
        if is_server_owner and r"\." in keyword:
            continue

        for word in keyword.lower().split("|"):
            word = word.strip()
            if word and word in content:
                await handle_violation(
                    message, f"kamu berkata kasar ({word})", int(points)
                )
                return

    await bot.process_commands(message)


async def handle_violation(message, reason, points):
    try:
        await message.delete()
    except discord.NotFound:
        pass
    except discord.HTTPException as e:
        logging.error("Gagal menghapus pesan: %s", e)

    uid = str(message.author.id)
    now = datetime.datetime.now(datetime.timezone.utc).timestamp()

    user_violations.setdefault(uid, []).append({
        "reason": reason,
        "points": points,
        "timestamp": now
    })
    save_violations()

    total = get_total_points(uid)
    action, duration = get_punishment(total)

    await give_punishment(
        message.author, message.guild, action,
        duration, reason, total, message.channel
    )


async def give_punishment(
    member, guild, action, duration, reason, total, channel
):
    police_channels = [
        guild.get_channel(channel_id) for channel_id in POLICE_CHANNEL_IDS
    ]
    announce = guild.get_channel(ANNOUNCE_CHANNEL_ID)
    jail = guild.get_channel(JAIL_CHANNEL_ID)

    embed = discord.Embed(
        title="Pelanggaran Terdeteksi",
        color=discord.Color.red()
    )
    embed.add_field(name="Nama", value=member.mention, inline=True)
    embed.add_field(name="Pelanggaran", value=reason, inline=True)
    embed.add_field(name="Total Poin", value=str(total), inline=True)
    embed.set_footer(text=f"Hukuman: {action}")

    try:
        if action == "warning":
            await channel.send(
                f"{member.mention}, kamu mendapat peringatan "
                f"karena: **{reason}**"
            )

        elif action == "timeout":
            until = datetime.datetime.now(
                datetime.timezone.utc
            ) + datetime.timedelta(seconds=duration)

            await member.timeout(until, reason=reason)

            jail = guild.get_channel(JAIL_CHANNEL_ID)
            jail_role = discord.utils.get(
                guild.roles,
                name="🔒narapidana"
            )

            if jail and jail_role:
                # Record recovery before adding the role, so a crash cannot
                # leave a jail role with no scheduled release.
                pending_punishments.append({
                    "guild_id": guild.id,
                    "user_id": member.id,
                    "action": "unjail",
                    "role_id": jail_role.id,
                    "expires_at": until.timestamp()
                })
                save_pending()
                await member.add_roles(jail_role, reason=reason)

                await jail.send(
                    f"{member.mention} dijebloskan ke penjara "
                    f"selama {duration // 3600} jam karena: **{reason}**"
                )

        elif action == "kick":
            await guild.kick(member, reason=reason)

        elif action == "tempban":
            expires = (
                datetime.datetime.now(datetime.timezone.utc).timestamp()
                + duration
            )
            pending_punishments.append({
                "guild_id": guild.id,
                "user_id": member.id,
                "action": "unban",
                "role_id": None,
                "expires_at": expires
            })
            save_pending()
            await guild.ban(member, reason=reason)

        elif action == "ban":
            await guild.ban(member, reason=reason)

        for police in police_channels:
            if police:
                await police.send(embed=embed)
        if announce:
            await announce.send(embed=embed)

    except discord.Forbidden:
        logging.error("Izin bot tidak cukup untuk menghukum %s", member)
    except discord.HTTPException as e:
        logging.error("Gagal memberikan hukuman: %s", e)
        
# ===== SIMULASI PAK POLISI =====

@bot.command(name="tespolisi")
@commands.has_permissions(administrator=True)
async def tes_polisi(ctx):
    if ctx.channel.id != TEST_CHANNEL_ID:
        return

    guild = ctx.guild
    if guild is None:
        return

    police_channels = [
        guild.get_channel(channel_id) for channel_id in POLICE_CHANNEL_IDS
    ]
    announce = guild.get_channel(ANNOUNCE_CHANNEL_ID)
    jail = guild.get_channel(JAIL_CHANNEL_ID)
    jail_role = discord.utils.get(
        guild.roles,
        name="🔒narapidana"
    )

    checks = [
        (
            f"Channel laporan Polisi ({len(POLICE_CHANNEL_IDS)})",
            all(channel is not None for channel in police_channels),
        ),
        ("Channel pengumuman kota", announce is not None),
        ("Channel penjara", jail is not None),
        ("Role 🔒narapidana", jail_role is not None),
        ("Database data Polisi", POLISI_DB_PATH.is_file()),
    ]

    lines = [
        "**🧪 SIMULASI PAK POLISI**",
        "",
        "**1. Pemeriksaan konfigurasi**",
    ]

    for label, ok in checks:
        lines.append(
            f"{'✅' if ok else '❌'} {label}: "
            f"{'Ditemukan' if ok else 'Tidak ditemukan'}"
        )

    lines.extend([
        "",
        "**2. Simulasi sistem poin**",
        "",
        "| Poin | Hukuman simulasi |",
        "|---:|---|",
        "| 1 | Peringatan |",
        "| 2 | Timeout 1 jam |",
        "| 3 | Timeout 24 jam |",
        "| 4 | Kick |",
        "| 5 | Ban 7 hari |",
        "| 6+ | Ban permanen |",
        "",
        "**3. Pemeriksaan penyimpanan**",
        f"🗄️ `polisi.sqlite3`: "
        f"{'Ada' if POLISI_DB_PATH.is_file() else 'Belum dibuat'}",
        "",
        "⚠️ **MODE SIMULASI**",
        "Tidak ada anggota yang dihukum, tidak ada poin yang diubah,",
        "dan tidak ada pesan pengumuman yang dikirim."
    ])

    await ctx.send("\n".join(lines))


@tes_polisi.error
async def tes_polisi_error(ctx, error):
    if isinstance(error, commands.MissingPermissions):
        await ctx.send("⛔ Perintah ini khusus administrator.")
        return

    logging.error(
        "Perintah tespolisi gagal: %s",
        type(error).__name__,
    )



async def shutdown():
    """Stop and await background loops before replacing this bot instance."""
    tasks_to_wait = []

    for loop in (
        cleanup_violations,
        process_pending_punishments,
        maintain_police_voice,
    ):
        task = loop.get_task()
        if task is not None:
            loop.cancel()
            tasks_to_wait.append(task)

    if tasks_to_wait:
        await asyncio.gather(*tasks_to_wait, return_exceptions=True)

    if not bot.is_closed():
        await bot.close()


async def start():
    async with bot:
        await bot.start(TOKEN)
