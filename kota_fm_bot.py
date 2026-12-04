import logging
import os
from dataclasses import dataclass

import discord
from discord import app_commands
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
COMMANDS_SYNCED = False

intents = discord.Intents.default()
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
            "KOTA FM belum terhubung. Jalankan /radio saat kamu berada di Voice Channel.",
            ephemeral=True,
        )
        return None
    if member_voice is None or member_voice.channel.id != voice_client.channel.id:
        await interaction.response.send_message(
            "Kamu harus berada di Voice Channel yang sama dengan KOTA FM untuk mengontrol radio.",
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
            await voice_client.disconnect()
            session["station"] = None
            await interaction.response.edit_message(
                embed=make_embed(interaction.guild_id),
                view=self.view,
            )
            return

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
        self.add_item(RadioControlButton("stop", "Stop & Leave", "⏹️", discord.ButtonStyle.danger))


@bot.tree.command(name="radio", description="Hubungkan KOTA FM dan tampilkan panel radio")
@app_commands.guild_only()
async def radio(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member) or interaction.user.voice is None:
        await interaction.response.send_message(
            "Masuk ke Voice Channel dulu, lalu jalankan /radio.",
            ephemeral=True,
        )
        return

    channel = interaction.user.voice.channel
    voice_client = interaction.guild.voice_client
    if voice_client is None:
        await channel.connect()
    elif voice_client.channel.id != channel.id:
        await interaction.response.send_message(
            f"KOTA FM sedang berada di {voice_client.channel.name}. "
            "Gunakan Voice Channel itu atau tekan Stop & Leave terlebih dahulu.",
            ephemeral=True,
        )
        return

    await interaction.response.send_message(
        embed=make_embed(interaction.guild_id),
        view=RadioPanel(),
    )


@bot.event
async def on_ready():
    global COMMANDS_SYNCED
    if COMMANDS_SYNCED:
        return
    try:
        await bot.tree.sync()
        COMMANDS_SYNCED = True
        log.info("KOTA FM ready as %s; slash commands synced", bot.user)
    except Exception:
        log.exception("Failed to sync slash commands")


if __name__ == "__main__":
    assert len(STATIONS) == 4 and len(STATION_BY_KEY) == 4
    token = os.getenv("KOTA_FM_TOKEN", "").strip()
    if not token:
        raise SystemExit("KOTA_FM_TOKEN belum diisi di environment hosting.")
    bot.add_view(RadioPanel())
    bot.run(token)
