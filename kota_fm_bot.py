import logging
import os
from dataclasses import dataclass

import discord
from discord.ext import commands
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("kota_fm")


@dataclass(frozen=True)
class Station:
    key: str
    name: str
    description: str
    url: str
    source_name: str


STATIONS = (
    Station("pop", "KOTA POP", "Pop dan hits anak muda", os.getenv("KOTA_FM_POP_URL", "").strip(), "Prambors"),
    Station("hits", "KOTA HITS", "Musik populer", os.getenv("KOTA_FM_HITS_URL", "").strip(), "Gen FM"),
    Station("indonesia", "KOTA INDONESIA", "Musik Indonesia", os.getenv("KOTA_FM_INDONESIA_URL", "").strip(), "I-Radio"),
    Station("nostalgia", "KOTA NOSTALGIA", "Lagu-lagu nostalgia", os.getenv("KOTA_FM_NOSTALGIA_URL", "").strip(), "Radio nostalgia"),
)
STATION_BY_KEY = {station.key: station for station in STATIONS}
SESSIONS: dict[int, dict[str, object]] = {}
TOKEN = os.getenv("KOTA_FM_TOKEN", "").strip()
RADIO_VOICE_CHANNEL_ID = 1578255816929312859
IDLE_LEAVE_SECONDS = 60
REJOIN_COOLDOWN_SECONDS = 120
IDLE_TASKS = {}
COOLDOWN_TASKS = {}
COOLDOWN_UNTIL = {}
GUILD_LOCKS = {}

intents = discord.Intents.default()
intents.voice_states = True
bot = commands.Bot(command_prefix="!", intents=intents)


def session_for(guild_id: int) -> dict[str, object]:
    return SESSIONS.setdefault(guild_id, {"station": None, "volume": 0.5})


def make_embed(guild_id: int) -> discord.Embed:
    session = session_for(guild_id)
    current = session["station"]
    embed = discord.Embed(
        title="📻 KOTA FM",
        description="**YOUR CITY, YOUR SOUND.**\nPilih saluran radio melalui tombol di bawah.",
        color=discord.Color.blurple(),
    )
    if isinstance(current, Station):
        embed.add_field(name="🔴 ON AIR", value=f"**{current.name}**\n{current.description}", inline=False)
        embed.add_field(name="Sumber", value=current.source_name, inline=True)
    else:
        embed.add_field(name="Status", value="Belum ada saluran yang diputar", inline=False)
    embed.add_field(name="Volume", value=f"{int(float(session['volume']) * 100)}%", inline=True)
    embed.set_footer(text="Satu saluran aktif untuk setiap server Discord")
    return embed


async def get_voice_session(interaction: discord.Interaction):
    if interaction.guild is None or not isinstance(interaction.user, discord.Member):
        await interaction.response.send_message("Fitur ini hanya bisa digunakan di server.", ephemeral=True)
        return None

    voice_client = interaction.guild.voice_client
    member_voice = interaction.user.voice
    if voice_client is None or not voice_client.is_connected():
        await interaction.response.send_message(
            "KOTA FM belum terhubung. Tunggu sampai ada member masuk ke Voice Channel radio.",
            ephemeral=True,
        )
        return None
    if voice_client.channel.id != RADIO_VOICE_CHANNEL_ID:
        await interaction.response.send_message("KOTA FM hanya boleh berada di Voice Channel radio.", ephemeral=True)
        return None
    if member_voice is None or member_voice.channel.id != RADIO_VOICE_CHANNEL_ID:
        await interaction.response.send_message(
            "Kamu harus berada di Voice Channel radio untuk mengontrol KOTA FM.",
            ephemeral=True,
        )
        return None
    return voice_client


class StationButton(discord.ui.Button):
    def __init__(self, station: Station, row: int):
        super().__init__(
            label=station.name,
            style=discord.ButtonStyle.primary,
            custom_id=f"kota_fm:station:{station.key}",
            row=row,
        )
        self.station = station

    async def callback(self, interaction: discord.Interaction):
        voice_client = await get_voice_session(interaction)
        if voice_client is None:
            return

        if not self.station.url:
            await interaction.response.send_message(
                f"URL streaming {self.station.name} belum dipasang di environment hosting.",
                ephemeral=True,
            )
            return
        if not self.station.url.startswith(("https://", "http://")):
            await interaction.response.send_message(
                "URL streaming harus diawali http:// atau https://.",
                ephemeral=True,
            )
            return

        session = session_for(interaction.guild_id)
        volume = float(session["volume"])
        try:
            if voice_client.is_playing() or voice_client.is_paused():
                voice_client.stop()
            audio = discord.FFmpegPCMAudio(
                self.station.url,
                before_options="-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
                options="-vn -loglevel warning",
            )
            source = discord.PCMVolumeTransformer(audio, volume=volume)
            voice_client.play(
                source,
                after=lambda error: log.error("Audio playback error: %s", error) if error else None,
            )
        except (discord.ClientException, OSError) as exc:
            log.exception("Failed to start station %s", self.station.key)
            await interaction.response.send_message(
                f"Gagal memulai stream: {type(exc).__name__}. Periksa URL dan FFmpeg.",
                ephemeral=True,
            )
            return

        session["station"] = self.station
        await interaction.response.edit_message(
            embed=make_embed(interaction.guild_id),
            view=self.view,
        )


class RadioControlButton(discord.ui.Button):
    def __init__(self, action: str, label: str, emoji: str, style: discord.ButtonStyle, row: int = 2):
        super().__init__(
            label=label,
            emoji=emoji,
            style=style,
            custom_id=f"kota_fm:control:{action}",
            row=row,
        )
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        voice_client = await get_voice_session(interaction)
        if voice_client is None:
            return
        session = session_for(interaction.guild_id)

        if self.action == "pause":
            if not voice_client.is_playing():
                await interaction.response.send_message("Tidak ada siaran yang sedang diputar.", ephemeral=True)
                return
            voice_client.pause()
        elif self.action == "resume":
            if not voice_client.is_paused():
                await interaction.response.send_message("Radio tidak sedang dijeda.", ephemeral=True)
                return
            voice_client.resume()
        elif self.action in ("vol_down", "vol_up"):
            source = voice_client.source
            if not isinstance(source, discord.PCMVolumeTransformer):
                await interaction.response.send_message(
                    "Putar saluran terlebih dahulu untuk mengatur volume.",
                    ephemeral=True,
                )
                return
            delta = -0.1 if self.action == "vol_down" else 0.1
            session["volume"] = max(0.0, min(1.0, float(session["volume"]) + delta))
            source.volume = float(session["volume"])
        elif self.action == "stop":
            if voice_client.is_playing() or voice_client.is_paused():
                voice_client.stop()
            session["station"] = None

        await interaction.response.edit_message(
            embed=make_embed(interaction.guild_id),
            view=self.view,
        )


class RadioPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        for index, station in enumerate(STATIONS):
            self.add_item(StationButton(station, row=0 if index < 2 else 1))
        self.add_item(RadioControlButton("pause", "Pause", "⏸️", discord.ButtonStyle.secondary))
        self.add_item(RadioControlButton("resume", "Resume", "▶️", discord.ButtonStyle.success))
        self.add_item(RadioControlButton("vol_down", "Vol −", "🔉", discord.ButtonStyle.secondary))
        self.add_item(RadioControlButton("vol_up", "Vol +", "🔊", discord.ButtonStyle.secondary))
        self.add_item(RadioControlButton("stop", "Stop Radio", "⏹️", discord.ButtonStyle.danger))


# Register persistent controls when imported by the shared bot supervisor.
bot.add_view(RadioPanel())


def guild_lock(guild_id: int):
    import asyncio
    return GUILD_LOCKS.setdefault(guild_id, asyncio.Lock())


def human_members(channel: discord.VoiceChannel):
    return [member for member in channel.members if not member.bot]


async def cleanup_orphaned_panels(channel: discord.VoiceChannel) -> None:
    """Remove old KOTA FM panels that survived a previous process."""
    try:
        async for message in channel.history(limit=50):
            if (
                bot.user is not None
                and message.author.id == bot.user.id
                and message.embeds
                and message.embeds[0].title == "📻 KOTA FM"
            ):
                await message.delete()
    except discord.HTTPException:
        log.exception("Could not clean up orphaned KOTA FM panels")


async def send_radio_panel(guild: discord.Guild):
    channel = bot.get_channel(RADIO_VOICE_CHANNEL_ID)
    if not isinstance(channel, discord.VoiceChannel):
        log.error("Target voice channel %s is unavailable", RADIO_VOICE_CHANNEL_ID)
        return
    old_message = SESSIONS.get(guild.id, {}).get("panel_message")
    if old_message is not None:
        try:
            await old_message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.exception("Could not remove previous KOTA FM panel")
    await cleanup_orphaned_panels(channel)
    message = await channel.send(embed=make_embed(guild.id), view=RadioPanel())
    session_for(guild.id)["panel_message"] = message


async def delete_radio_panel(guild_id: int):
    message = SESSIONS.get(guild_id, {}).get("panel_message")
    if message is not None:
        try:
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.exception("Could not delete KOTA FM panel")
    if guild_id in SESSIONS:
        SESSIONS[guild_id].pop("panel_message", None)
        SESSIONS[guild_id]["station"] = None


async def join_after_cooldown(guild: discord.Guild, delay: float):
    import asyncio
    await asyncio.sleep(delay)
    async with guild_lock(guild.id):
        channel = bot.get_channel(RADIO_VOICE_CHANNEL_ID)
        if not isinstance(channel, discord.VoiceChannel) or not human_members(channel):
            return
        voice_client = guild.voice_client
        if voice_client is not None and voice_client.is_connected():
            return
        try:
            await channel.connect()
            await send_radio_panel(guild)
            log.info("KOTA FM auto-connected after cooldown in guild %s", guild.id)
        except (discord.ClientException, discord.HTTPException, OSError):
            log.exception("KOTA FM failed to reconnect after cooldown in guild %s", guild.id)


async def leave_when_empty(guild: discord.Guild):
    import asyncio
    await asyncio.sleep(IDLE_LEAVE_SECONDS)
    async with guild_lock(guild.id):
        channel = bot.get_channel(RADIO_VOICE_CHANNEL_ID)
        voice_client = guild.voice_client
        if not isinstance(channel, discord.VoiceChannel) or human_members(channel):
            return
        if voice_client is None or not voice_client.is_connected():
            return
        if voice_client.channel.id != RADIO_VOICE_CHANNEL_ID:
            return
        if voice_client.is_playing() or voice_client.is_paused():
            voice_client.stop()
        await voice_client.disconnect()
        await delete_radio_panel(guild.id)
        COOLDOWN_UNTIL[guild.id] = asyncio.get_running_loop().time() + REJOIN_COOLDOWN_SECONDS
        log.info("KOTA FM left empty voice channel in guild %s; 2-minute cooldown started", guild.id)


@bot.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    if member.bot:
        return
    joined_target = after.channel is not None and after.channel.id == RADIO_VOICE_CHANNEL_ID
    left_target = before.channel is not None and before.channel.id == RADIO_VOICE_CHANNEL_ID
    if not joined_target and not left_target:
        return

    guild = member.guild
    import asyncio
    async with guild_lock(guild.id):
        channel = bot.get_channel(RADIO_VOICE_CHANNEL_ID)
        if not isinstance(channel, discord.VoiceChannel):
            log.error("Configured KOTA FM voice channel %s not found", RADIO_VOICE_CHANNEL_ID)
            return

        if human_members(channel):
            pending = IDLE_TASKS.pop(guild.id, None)
            if pending is not None and not pending.done():
                pending.cancel()

            voice_client = guild.voice_client
            if voice_client is not None and voice_client.is_connected():
                if voice_client.channel.id != RADIO_VOICE_CHANNEL_ID:
                    log.warning("KOTA FM is connected to an unexpected voice channel in guild %s", guild.id)
                    return
                if SESSIONS.get(guild.id, {}).get("panel_message") is None:
                    await send_radio_panel(guild)
                return

            now = asyncio.get_running_loop().time()
            cooldown = COOLDOWN_UNTIL.get(guild.id, 0)
            if now < cooldown:
                remaining = max(1, int(cooldown - now + 0.999))
                minutes, seconds = divmod(remaining, 60)
                await channel.send(
                    "📻 KOTA FM sedang cooldown. Tunggu **"
                    + str(minutes).zfill(2) + ":" + str(seconds).zfill(2)
                    + "** lagi. Bot akan masuk otomatis jika masih ada member di sini."
                )
                pending_cooldown = COOLDOWN_TASKS.get(guild.id)
                if pending_cooldown is None or pending_cooldown.done():
                    COOLDOWN_TASKS[guild.id] = asyncio.create_task(join_after_cooldown(guild, cooldown - now))
                return

            try:
                await channel.connect()
                await send_radio_panel(guild)
                log.info("KOTA FM auto-connected in guild %s", guild.id)
            except (discord.ClientException, discord.HTTPException, OSError):
                log.exception("KOTA FM failed to auto-connect in guild %s", guild.id)
            return

        voice_client = guild.voice_client
        if voice_client is not None and voice_client.is_connected() and voice_client.channel.id == RADIO_VOICE_CHANNEL_ID:
            pending = IDLE_TASKS.get(guild.id)
            if pending is None or pending.done():
                IDLE_TASKS[guild.id] = asyncio.create_task(leave_when_empty(guild))


async def restore_radio_presence() -> None:
    """Rejoin the target voice channel after a process or gateway reconnect."""
    for guild in bot.guilds:
        channel = bot.get_channel(RADIO_VOICE_CHANNEL_ID)
        if not isinstance(channel, discord.VoiceChannel) or not human_members(channel):
            continue
        async with guild_lock(guild.id):
            voice_client = guild.voice_client
            if voice_client is not None and voice_client.is_connected():
                continue
            try:
                await channel.connect()
                await send_radio_panel(guild)
                log.info("KOTA FM restored voice presence in guild %s", guild.id)
            except (discord.ClientException, discord.HTTPException, OSError):
                log.exception("KOTA FM could not restore voice presence in guild %s", guild.id)


async def shutdown() -> None:
    """Stop radio audio, disconnect voice, and cancel timers before supervisor restart."""
    import asyncio

    tasks = [*IDLE_TASKS.values(), *COOLDOWN_TASKS.values()]
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    IDLE_TASKS.clear()
    COOLDOWN_TASKS.clear()

    for guild in bot.guilds:
        voice_client = guild.voice_client
        if voice_client is None:
            continue
        if voice_client.is_playing() or voice_client.is_paused():
            voice_client.stop()
        if voice_client.is_connected():
            try:
                await voice_client.disconnect(force=True)
            except (discord.ClientException, discord.HTTPException):
                log.exception("KOTA FM voice shutdown failed in guild %s", guild.id)


@bot.event
async def on_ready():
    log.info("KOTA FM ready as %s", bot.user)
    channel = bot.get_channel(RADIO_VOICE_CHANNEL_ID)
    if isinstance(channel, discord.VoiceChannel):
        await cleanup_orphaned_panels(channel)
    await restore_radio_presence()


if __name__ == "__main__":
    assert len(STATIONS) == 4 and len(STATION_BY_KEY) == 4
    if not TOKEN:
        raise SystemExit("KOTA_FM_TOKEN belum diisi di environment hosting.")
    bot.run(TOKEN)
