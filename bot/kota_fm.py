from __future__ import annotations
BOT_METADATA = {"id": "kota_fm", "name": "KOTA FM", "icon": None}


import asyncio
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import discord

ROOT = Path(__file__).resolve().parents[1]
STATIONS_FILE = ROOT / "config" / "kota_fm_stations.json"
VOICE_CHANNEL_ID = int(os.getenv("KOTA_FM_VOICE_CHANNEL_ID", "1578255816929312859"))
IDLE_LEAVE_SECONDS = 60
REJOIN_COOLDOWN_SECONDS = 120
FFMPEG_PATH = os.getenv("KOTA_FM_FFMPEG_PATH", "").strip()
DEFAULT_VOLUME = 0.5
MAX_VOLUME = 1.0
MIN_VOLUME = 0.1

logging.basicConfig(
    level=os.getenv("KOTA_FM_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s [KOTA-FM] %(message)s",
)
log = logging.getLogger("kota_fm")


def load_stations(path: Path = STATIONS_FILE) -> dict[str, dict[str, str]]:
    """Load trusted station URLs from the local config; never accept URLs from Discord."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Konfigurasi stasiun tidak bisa dibaca: {exc}") from exc

    if not isinstance(data, dict) or not data:
        raise RuntimeError("Daftar stasiun KOTA FM kosong atau formatnya salah.")

    stations: dict[str, dict[str, str]] = {}
    for key, station in data.items():
        if not isinstance(key, str) or not key.replace("_", "").isalnum():
            raise RuntimeError(f"ID stasiun tidak valid: {key!r}")
        if not isinstance(station, dict):
            raise RuntimeError(f"Data stasiun {key} harus berupa object.")

        name = station.get("name")
        stream_url = station.get("stream_url")
        website = station.get("website", "")
        if not isinstance(name, str) or not name.strip():
            raise RuntimeError(f"Nama stasiun {key} tidak valid.")
        if not isinstance(stream_url, str):
            raise RuntimeError(f"URL stream {key} tidak valid.")

        parsed = urlparse(stream_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise RuntimeError(f"Stream {key} wajib memakai URL HTTPS yang valid.")
        if website:
            site = urlparse(website)
            if site.scheme != "https" or not site.hostname:
                raise RuntimeError(f"Website {key} harus memakai HTTPS.")

        stations[key] = {
            "name": name.strip(),
            "stream_url": stream_url,
            "website": website,
        }

    if len(stations) > 15:
        raise RuntimeError("Maksimal 15 stasiun bisa ditampilkan pada panel Discord.")
    return stations


def resolve_ffmpeg_path() -> str:
    """Prefer the configured executable, then fall back to bundled FFmpeg."""
    candidates: list[tuple[str, str]] = []
    if FFMPEG_PATH:
        candidates.append((FFMPEG_PATH, "KOTA_FM_FFMPEG_PATH"))

    try:
        import imageio_ffmpeg
        bundled = imageio_ffmpeg.get_ffmpeg_exe()
        if not any(path == bundled for path, _ in candidates):
            candidates.append((bundled, "imageio-ffmpeg"))
    except (ImportError, RuntimeError, OSError) as exc:
        if not candidates:
            raise RuntimeError(
                "FFmpeg tidak tersedia. Pastikan dependency imageio-ffmpeg terpasang."
            ) from exc
        log.warning("FFmpeg bundled tidak bisa dimuat: %s", exc)

    errors: list[str] = []
    for executable, source in candidates:
        try:
            result = subprocess.run(
                [executable, "-version"],
                check=True,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{source} ({executable}): {exc}")
            log.warning("FFmpeg dari %s tidak bisa dijalankan: %s", source, exc)
            continue

        version = result.stdout.splitlines()[0] if result.stdout else "versi tidak diketahui"
        log.info("FFmpeg ditemukan melalui %s: %s (%s).", source, executable, version)
        return executable

    raise RuntimeError("FFmpeg tidak tersedia: " + "; ".join(errors))

def ffmpeg_options() -> dict[str, str]:
    return {
        "before_options": (
            "-nostdin -reconnect 1 -reconnect_streamed 1 "
            "-reconnect_delay_max 5 -rw_timeout 15000000"
        ),
        "options": "-vn -loglevel info",
    }


class DiagnosticAudioSource(discord.AudioSource):
    """Count PCM frames read by discord.py without changing the audio payload."""

    def __init__(self, source: discord.AudioSource, stats: dict[str, int], label: str):
        self.source = source
        self.stats = stats
        self.label = label

    def read(self) -> bytes:
        try:
            data = self.source.read()
        except Exception:
            self.stats["read_errors"] += 1
            log.exception("AudioSource.read gagal untuk %s.", self.label)
            raise
        if data:
            self.stats["pcm_frames"] += 1
            self.stats["pcm_bytes"] += len(data)
            if self.stats["pcm_frames"] % 500 == 0:
                log.info(
                    "AUDIO-DIAG %s: PCM frames=%s bytes=%s; voice packets=%s send_errors=%s.",
                    self.label, self.stats["pcm_frames"], self.stats["pcm_bytes"],
                    self.stats["voice_packets"], self.stats["send_errors"],
                )
        else:
            self.stats["empty_reads"] += 1
            if self.stats["empty_reads"] == 1:
                log.warning("AUDIO-DIAG %s: AudioSource.read mengembalikan data kosong.", self.label)
        return data

    def is_opus(self) -> bool:
        return self.source.is_opus()

    def cleanup(self) -> None:
        self.source.cleanup()


class RadioController:
    def __init__(self, client: discord.Client, stations: dict[str, dict[str, str]]):
        self.client = client
        self.stations = stations
        self.voice_client: discord.VoiceClient | None = None
        self.voice_channel: discord.VoiceChannel | None = None
        self.panel_message: discord.Message | None = None
        self.panel_view: RadioPanel | None = None
        self.station_key: str | None = None
        self.volume = DEFAULT_VOLUME
        self.paused = False
        self.leave_task: asyncio.Task | None = None
        self.rejoin_task: asyncio.Task | None = None
        self.cooldown_until = 0.0
        self.lock = asyncio.Lock()
        self.cooldown_notice_at = 0.0
        self.audio_diag: dict[str, int] = {}
        self._diagnostic_voice_client: discord.VoiceClient | None = None

    def human_members(self) -> list[discord.Member]:
        # Resolve the configured channel before checking its members. The first
        # voice-state event can arrive before ensure_voice_connection() runs.
        channel = self.voice_channel or self.client.get_channel(VOICE_CHANNEL_ID)
        if not isinstance(channel, discord.VoiceChannel):
            return []
        self.voice_channel = channel
        return [member for member in channel.members if not member.bot]

    def is_member_in_radio_channel(self, member: discord.Member) -> bool:
        return (
            member.voice is not None
            and member.voice.channel is not None
            and member.voice.channel.id == VOICE_CHANNEL_ID
        )

    async def post_channel_message(self, content: str) -> None:
        channel = self.client.get_partial_messageable(VOICE_CHANNEL_ID)
        try:
            await channel.send(content)
        except (discord.HTTPException, discord.Forbidden):
            log.exception("Gagal mengirim pesan ke chat voice channel.")

    async def update_panel(self) -> None:
        if self.panel_message is None or self.panel_view is None:
            return
        try:
            await self.panel_message.edit(embed=self.make_embed(), view=self.panel_view)
        except discord.NotFound:
            self.panel_message = None
        except discord.HTTPException:
            log.exception("Gagal memperbarui panel radio.")

    def make_embed(self) -> discord.Embed:
        if self.station_key and self.station_key in self.stations:
            station = self.stations[self.station_key]
            current = f"**{station['name']}**"
            if station.get("website"):
                current += f"\n{station['website']}"
        else:
            current = "Belum ada stasiun yang diputar."

        if self.paused:
            status = "Dijeda"
        elif self.voice_client and self.voice_client.is_playing():
            status = "Sedang mengudara"
        elif self.voice_client and self.voice_client.is_connected():
            status = "Terhubung · pilih stasiun"
        else:
            status = "Menunggu member di voice channel"

        embed = discord.Embed(
            title="KOTA FM 📻",
            description="**Your City, Your Sound**\nPilih stasiun dan nikmati siarannya bersama.",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Status", value=status, inline=True)
        embed.add_field(name="Stasiun", value=current, inline=True)
        embed.add_field(name="Volume", value=f"{round(self.volume * 100)}%", inline=True)
        embed.set_footer(text="Kontrol hanya bisa digunakan member di voice channel KOTA FM.")
        return embed

    def install_voice_diagnostics(self) -> None:
        vc = self.voice_client
        if not vc or self._diagnostic_voice_client is vc:
            return
        original_send = vc.send_audio_packet
        connection = vc._connection
        original_transport_send = connection.send_packet
        original_packet_build = vc._get_voice_packet
        voice_ws = getattr(connection, "ws", None)

        def log_dave_state(event: str) -> None:
            session = getattr(connection, "dave_session", None)
            log.info(
                "DAVE-DIAG %s: protocol=%s max_protocol=%s session=%s ready=%s "
                "can_encrypt=%s pending=%s downgraded=%s.",
                event,
                getattr(connection, "dave_protocol_version", None),
                getattr(connection, "max_dave_protocol_version", None),
                type(session).__name__ if session is not None else None,
                getattr(session, "ready", None),
                getattr(connection, "can_encrypt", None),
                dict(getattr(connection, "dave_pending_transitions", {}) or {}),
                getattr(connection, "dave_downgraded", None),
            )

        if voice_ws is not None and not getattr(voice_ws, "_kota_fm_diag_wrapped", False):
            original_received_message = voice_ws.received_message
            original_received_binary = voice_ws.received_binary_message

            async def tracked_received_message(message: dict) -> None:
                opcode = message.get("op")
                if opcode in (21, 22, 23, 24):
                    log_dave_state(f"gateway-op-{opcode}-before")
                try:
                    await original_received_message(message)
                except Exception:
                    log.exception("DAVE-DIAG gagal memproses voice gateway opcode=%s.", opcode)
                    raise
                finally:
                    if opcode in (21, 22, 23, 24):
                        log_dave_state(f"gateway-op-{opcode}-after")

            async def tracked_received_binary(message: bytes) -> None:
                opcode = message[2] if len(message) > 2 else None
                if opcode in (25, 26, 27, 28, 29, 30, 31):
                    log_dave_state(f"mls-op-{opcode}-before")
                try:
                    await original_received_binary(message)
                except Exception:
                    log.exception("DAVE-DIAG gagal memproses voice binary opcode=%s.", opcode)
                    raise
                finally:
                    if opcode in (25, 26, 27, 28, 29, 30, 31):
                        log_dave_state(f"mls-op-{opcode}-after")

            voice_ws.received_message = tracked_received_message
            voice_ws.received_binary_message = tracked_received_binary
            voice_ws._kota_fm_diag_wrapped = True
            log_dave_state("voice-websocket-hook-installed")
        else:
            log.warning("DAVE-DIAG voice websocket belum tersedia saat diagnostik dipasang.")

        def tracked_transport_send(packet: bytes) -> None:
            stats = self.audio_diag
            try:
                original_transport_send(packet)
                stats["transport_packets"] = stats.get("transport_packets", 0) + 1
                stats["transport_bytes"] = stats.get("transport_bytes", 0) + len(packet)
            except Exception:
                stats["transport_errors"] = stats.get("transport_errors", 0) + 1
                log.exception("AUDIO-DIAG transport UDP gagal menerima paket untuk dikirim.")
                raise

        def tracked_packet_build(data: bytes) -> bytes:
            stats = self.audio_diag
            try:
                packet = original_packet_build(data)
                stats["packet_builds"] = stats.get("packet_builds", 0) + 1
                stats["packet_bytes"] = stats.get("packet_bytes", 0) + len(packet)
                return packet
            except Exception:
                stats["packet_build_errors"] = stats.get("packet_build_errors", 0) + 1
                log.exception("AUDIO-DIAG gagal membentuk/enkripsi paket voice (RTP/DAVE).")
                raise

        def tracked_send(data: bytes, *, encode: bool = True) -> None:
            stats = self.audio_diag
            try:
                original_send(data, encode=encode)
                stats["voice_packets"] = stats.get("voice_packets", 0) + 1
                stats["voice_bytes"] = stats.get("voice_bytes", 0) + len(data)
                if stats["voice_packets"] % 500 == 0:
                    ws = getattr(connection, "ws", None)
                    dave = getattr(connection, "dave_session", None)
                    log.info(
                        "AUDIO-DIAG Discord send: input_packets=%s input_bytes=%s "
                        "packet_builds=%s packet_build_errors=%s transport_packets=%s "
                        "transport_errors=%s send_errors=%s encoder=%s mode=%s "
                        "voice_ws_latency=%.3fs dave_session=%s can_encrypt=%s "
                        "dave_protocol=%s dave_ready=%s dave_pending=%s.",
                        stats["voice_packets"], stats["voice_bytes"],
                        stats.get("packet_builds", 0), stats.get("packet_build_errors", 0),
                        stats.get("transport_packets", 0), stats.get("transport_errors", 0),
                        stats["send_errors"], type(getattr(vc, "encoder", None)).__name__,
                        getattr(connection, "mode", None),
                        getattr(ws, "latency", float("inf")),
                        dave is not None, getattr(connection, "can_encrypt", None),
                        getattr(connection, "dave_protocol_version", None),
                        getattr(dave, "ready", None),
                        dict(getattr(connection, "dave_pending_transitions", {}) or {}),
                    )
            except Exception:
                stats["send_errors"] = stats.get("send_errors", 0) + 1
                log.exception("AUDIO-DIAG gagal memproses paket audio Discord.")
                raise

        connection.send_packet = tracked_transport_send
        vc._get_voice_packet = tracked_packet_build
        vc.send_audio_packet = tracked_send
        self._diagnostic_voice_client = vc
        log.info(
            "VOICE-DIAG: connected=%s channel=%s opus_loaded=%s latency=%.3fs.",
            vc.is_connected(), getattr(vc.channel, "id", None),
            discord.opus.is_loaded(), getattr(vc, "latency", float("nan")),
        )

    async def ensure_voice_connection(self) -> bool:
        channel = self.client.get_channel(VOICE_CHANNEL_ID)
        if not isinstance(channel, discord.VoiceChannel):
            log.error("Voice channel KOTA FM %s tidak ditemukan.", VOICE_CHANNEL_ID)
            return False

        self.voice_channel = channel
        if self.voice_client and self.voice_client.is_connected():
            if self.voice_client.channel.id != channel.id:
                await self.voice_client.move_to(channel)
            return True

        try:
            self.voice_client = await channel.connect(timeout=20, reconnect=True)
            self.install_voice_diagnostics()
            log.info("Terhubung ke voice channel %s.", channel.id)
            return True
        except (discord.ClientException, discord.HTTPException, asyncio.TimeoutError):
            log.exception("KOTA FM gagal masuk voice channel.")
            self.voice_client = None
            return False

    async def join_and_post_panel(self) -> None:
        async with self.lock:
            if not self.human_members():
                return
            if time.monotonic() < self.cooldown_until:
                return
            if not await self.ensure_voice_connection():
                return
            if self.panel_message is None:
                view = RadioPanel(self)
                self.panel_view = view
                try:
                    self.panel_message = await self.client.get_partial_messageable(
                        VOICE_CHANNEL_ID
                    ).send(embed=self.make_embed(), view=view)
                except (discord.HTTPException, discord.Forbidden):
                    log.exception("Gagal membuat panel KOTA FM.")
            await self.update_panel()

    async def queue_join_after_cooldown(self) -> None:
        if self.rejoin_task and not self.rejoin_task.done():
            return

        async def wait_then_join() -> None:
            remaining = max(0.0, self.cooldown_until - time.monotonic())
            await asyncio.sleep(remaining)
            if self.human_members():
                await self.join_and_post_panel()

        self.rejoin_task = asyncio.create_task(wait_then_join(), name="kota-fm-rejoin")

    async def member_joined(self) -> None:
        if self.leave_task and not self.leave_task.done():
            self.leave_task.cancel()
            self.leave_task = None

        if time.monotonic() < self.cooldown_until:
            now = time.monotonic()
            if now - self.cooldown_notice_at >= 10:
                remaining = max(1, int(self.cooldown_until - now))
                await self.post_channel_message(
                    f"📻 KOTA FM sedang cooldown. Bot bisa masuk kembali sekitar {remaining} detik lagi."
                )
                self.cooldown_notice_at = now
            await self.queue_join_after_cooldown()
            return

        await self.join_and_post_panel()

    async def member_left_or_joined(self) -> None:
        if self.human_members():
            if self.leave_task and not self.leave_task.done():
                self.leave_task.cancel()
                self.leave_task = None
            return

        if self.voice_client and self.voice_client.is_connected():
            if self.leave_task is None or self.leave_task.done():
                self.leave_task = asyncio.create_task(
                    self.leave_when_empty(), name="kota-fm-idle-leave"
                )

    async def leave_when_empty(self) -> None:
        try:
            await asyncio.sleep(IDLE_LEAVE_SECONDS)
            if self.human_members():
                return
            await self.disconnect_and_cleanup(start_cooldown=True)
        except asyncio.CancelledError:
            raise

    async def disconnect_and_cleanup(self, start_cooldown: bool) -> None:
        async with self.lock:
            if self.voice_client and self.voice_client.is_connected():
                self.voice_client.stop()
                try:
                    await self.voice_client.disconnect(force=True)
                except discord.HTTPException:
                    log.exception("Gagal memutus koneksi voice KOTA FM.")
            self.voice_client = None
            self.station_key = None
            self.paused = False

            if self.panel_message:
                try:
                    await self.panel_message.delete()
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    log.warning("Panel KOTA FM tidak bisa dihapus atau sudah tidak ada.")
            self.panel_message = None
            self.panel_view = None

            if start_cooldown:
                self.cooldown_until = time.monotonic() + REJOIN_COOLDOWN_SECONDS
                log.info("Cooldown masuk kembali aktif selama %s detik.", REJOIN_COOLDOWN_SECONDS)

    async def play_station(self, key: str) -> tuple[bool, str]:
        if key not in self.stations:
            return False, "Stasiun tidak ditemukan."
        if not self.voice_client or not self.voice_client.is_connected():
            return False, "KOTA FM belum terhubung ke voice channel."

        station = self.stations[key]
        try:
            self.voice_client.stop()
            source = discord.FFmpegPCMAudio(
                station["stream_url"],
                executable=FFMPEG_PATH,
                **ffmpeg_options(),
            )
            audio = discord.PCMVolumeTransformer(source, volume=self.volume)
            self.audio_diag = {
                "pcm_frames": 0, "pcm_bytes": 0, "empty_reads": 0,
                "read_errors": 0, "voice_packets": 0, "voice_bytes": 0,
                "send_errors": 0, "packet_builds": 0, "packet_bytes": 0,
                "packet_build_errors": 0, "transport_packets": 0,
                "transport_bytes": 0, "transport_errors": 0,
            }
            play_stats = self.audio_diag
            diagnostic_audio = DiagnosticAudioSource(audio, play_stats, key)
            log.info(
                "AUDIO-DIAG start %s: opus_loaded=%s connected=%s playing_before=%s "
                "paused_before=%s volume=%.2f channel=%s.",
                key, discord.opus.is_loaded(), self.voice_client.is_connected(),
                self.voice_client.is_playing(), self.voice_client.is_paused(),
                self.volume, getattr(self.voice_client.channel, "id", None),
            )

            def after_playback(error: Exception | None) -> None:
                log.info(
                    "AUDIO-DIAG end %s: pcm_frames=%s pcm_bytes=%s empty_reads=%s "
                    "read_errors=%s voice_packets=%s voice_bytes=%s send_errors=%s.",
                    key, play_stats.get("pcm_frames", 0), play_stats.get("pcm_bytes", 0),
                    play_stats.get("empty_reads", 0), play_stats.get("read_errors", 0),
                    play_stats.get("voice_packets", 0), play_stats.get("voice_bytes", 0),
                    play_stats.get("send_errors", 0),
                )
                if error:
                    log.error("Stream playback error pada %s: %s", key, error)
                    return
                process = getattr(source, "_process", None)
                return_code = process.poll() if process else None
                log.warning(
                    "Stream %s berhenti. FFmpeg return code: %s.",
                    key,
                    return_code,
                )

            self.voice_client.play(diagnostic_audio, after=after_playback)
            log.info(
                "AUDIO-DIAG encoder ready: encoder=%s opus_loaded_after_play=%s "
                "voice_connected=%s mode=%s secret_key_len=%s.",
                type(getattr(self.voice_client, "encoder", None)).__name__,
                discord.opus.is_loaded(), self.voice_client.is_connected(),
                getattr(self.voice_client._connection, "mode", None),
                len(getattr(self.voice_client, "secret_key", []) or []),
            )
            self.station_key = key
            self.paused = False
            await self.update_panel()
            log.info("Memutar stasiun %s.", key)
            return True, f"Sekarang memutar **{station['name']}**."
        except (discord.ClientException, discord.OpusNotLoaded, OSError):
            log.exception("Gagal memulai stream stasiun %s.", key)
            return False, "Stream gagal diputar. Coba tombol Refresh / Reconnect."

    async def set_volume(self, delta: float) -> str:
        self.volume = min(MAX_VOLUME, max(MIN_VOLUME, round(self.volume + delta, 2)))
        source = self.voice_client.source if self.voice_client else None
        if isinstance(source, discord.PCMVolumeTransformer):
            source.volume = self.volume
        await self.update_panel()
        return f"Volume KOTA FM: **{round(self.volume * 100)}%**."

    async def control(self, action: str) -> str:
        if not self.voice_client or not self.voice_client.is_connected():
            return "KOTA FM belum terhubung."

        if action == "pause":
            if self.voice_client.is_playing():
                self.voice_client.pause()
                self.paused = True
                await self.update_panel()
                return "Radio dijeda."
            return "Tidak ada stream yang sedang diputar."

        if action == "resume":
            if self.voice_client.is_paused():
                self.voice_client.resume()
                self.paused = False
                await self.update_panel()
                return "Radio dilanjutkan."
            return "Radio tidak sedang dijeda."

        if action == "stop":
            self.voice_client.stop()
            self.station_key = None
            self.paused = False
            await self.update_panel()
            return "Radio dihentikan. Bot tetap berada di voice channel."

        if action == "refresh":
            if not self.station_key:
                return "Pilih stasiun terlebih dahulu."
            ok, message = await self.play_station(self.station_key)
            return message

        return "Kontrol tidak dikenal."


class RadioPanel(discord.ui.View):
    def __init__(self, controller: RadioController):
        super().__init__(timeout=None)
        self.controller = controller

        station_rows = (len(controller.stations) + 4) // 5
        for index, (key, station) in enumerate(controller.stations.items()):
            button = discord.ui.Button(
                label=station["name"][:80],
                style=discord.ButtonStyle.primary,
                custom_id=f"kota_fm:station:{key}",
                row=index // 5,
            )

            async def station_callback(
                interaction: discord.Interaction,
                station_key: str = key,
            ) -> None:
                await self.handle(interaction, "station", station_key)

            button.callback = station_callback
            self.add_item(button)

        controls = (
            ("⏸ Pause", "pause", discord.ButtonStyle.secondary),
            ("▶ Resume", "resume", discord.ButtonStyle.success),
            ("⏹ Stop", "stop", discord.ButtonStyle.danger),
            ("－ Volume", "volume_down", discord.ButtonStyle.secondary),
            ("＋ Volume", "volume_up", discord.ButtonStyle.secondary),
            ("↻ Refresh", "refresh", discord.ButtonStyle.secondary),
        )
        for index, (label, action, style) in enumerate(controls):
            button = discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"kota_fm:control:{action}",
                row=station_rows + (index // 5),
            )

            async def control_callback(
                interaction: discord.Interaction,
                selected_action: str = action,
            ) -> None:
                await self.handle(interaction, selected_action)

            button.callback = control_callback
            self.add_item(button)

    async def handle(
        self,
        interaction: discord.Interaction,
        action: str,
        station_key: str | None = None,
    ) -> None:
        member = interaction.user
        if not isinstance(member, discord.Member) or not self.controller.is_member_in_radio_channel(member):
            await interaction.response.send_message(
                "Kamu harus berada di voice channel KOTA FM untuk memakai kontrol ini.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        if action == "station":
            ok, message = await self.controller.play_station(station_key or "")
        elif action == "volume_up":
            ok, message = True, await self.controller.set_volume(0.1)
        elif action == "volume_down":
            ok, message = True, await self.controller.set_volume(-0.1)
        else:
            message = await self.controller.control(action)
            ok = not message.startswith(("KOTA FM belum", "Tidak ada", "Pilih stasiun"))
        await interaction.followup.send(message, ephemeral=True)


intents = discord.Intents.default()
intents.voice_states = True
client = discord.Client(intents=intents)
stations = load_stations()
controller = RadioController(client, stations)
panel_registered = False


@client.event
async def on_ready() -> None:
    global panel_registered
    if not panel_registered:
        client.add_view(RadioPanel(controller))
        panel_registered = True
    log.info("KOTA FM siap sebagai %s.", client.user)
    channel = client.get_channel(VOICE_CHANNEL_ID)
    if isinstance(channel, discord.VoiceChannel) and any(
        not member.bot for member in channel.members
    ):
        await controller.member_joined()


@client.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    if client.user and member.id == client.user.id:
        if before.channel and after.channel is None:
            controller.voice_client = None
            controller.cooldown_until = time.monotonic() + REJOIN_COOLDOWN_SECONDS
            await controller.member_left_or_joined()
            if controller.human_members():
                await controller.queue_join_after_cooldown()
        return

    if member.bot:
        return

    entered = after.channel is not None and after.channel.id == VOICE_CHANNEL_ID
    left = before.channel is not None and before.channel.id == VOICE_CHANNEL_ID

    if entered:
        await controller.member_joined()
    elif left:
        await controller.member_left_or_joined()


async def main() -> None:
    global FFMPEG_PATH
    FFMPEG_PATH = resolve_ffmpeg_path()
    token = os.getenv("KOTA_FM_TOKEN", "").strip()
    if not token:
        raise RuntimeError("KOTA_FM_TOKEN belum diatur.")
    try:
        await client.start(token)
    finally:
        if controller.leave_task and not controller.leave_task.done():
            controller.leave_task.cancel()
        if controller.rejoin_task and not controller.rejoin_task.done():
            controller.rejoin_task.cancel()
        if controller.voice_client and controller.voice_client.is_connected():
            controller.voice_client.stop()
            await controller.voice_client.disconnect(force=True)
        await client.close()


if __name__ == "__main__":
    asyncio.run(main())
