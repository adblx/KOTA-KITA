
"""Standalone Bot Marketing: audit, analysis, and draft generation."""

from __future__ import annotations
BOT_METADATA = {"id": "ai_marketing", "name": "AI Marketing", "icon": None}


import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone, timedelta, time as datetime_time
from zoneinfo import ZoneInfo
from pathlib import Path

import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

from ai_workers.config import Settings, env_int
from ai_workers.database import Database
from ai_workers.inference import InferenceClient


# ============================================================
# ENVIRONMENT
# ============================================================

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


SCORE_WEIGHTS = {
    "bukti": 30,
    "relevansi": 25,
    "kelayakan": 20,
    "keterukuran": 15,
    "risiko_dan_kebaruan": 10,
}
MIN_PROPOSAL_SCORE = 75


def score_candidate(item: dict) -> tuple[int, bool]:
    """Calculate a conservative 0–100 score from bounded, explicit components."""
    components = item.get("skor")
    if not isinstance(components, dict):
        return 0, False

    values = []
    for name, maximum in SCORE_WEIGHTS.items():
        value = components.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
            return 0, False
        values.append(value)
    return sum(values), True


def split_discord_message(content: str, limit: int = 1800):
    """Membagi laporan menjadi beberapa pesan tanpa memotong kata."""

    content = str(content or "")

    if not content:
        return ["Laporan kosong."]

    chunks = []
    current = ""

    for paragraph in content.split("\n\n"):
        candidate = paragraph if not current else current + "\n\n" + paragraph

        if len(candidate) <= limit:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        # Pecah paragraf yang lebih panjang dari batas Discord.
        lines = paragraph.splitlines() or [paragraph]

        for line in lines:
            while len(line) > limit:
                available = limit - len(current) - (1 if current else 0)

                if available <= 0:
                    chunks.append(current)
                    current = ""
                    available = limit

                cut = line.rfind(" ", 0, available + 1)

                if cut <= 0:
                    cut = available

                piece = line[:cut]
                line = line[cut:].lstrip()

                if current:
                    current += "\n"

                current += piece

                if len(current) >= limit - 20:
                    chunks.append(current)
                    current = ""

            candidate = line if not current else current + "\n" + line

            if len(candidate) <= limit:
                current = candidate
            else:
                if current:
                    chunks.append(current)

                current = line

    if current:
        chunks.append(current)

    return chunks or ["Laporan kosong."]


def normalize_marketing_publication(raw: str, expected_channel_id: int) -> str:
    """Extract exactly one approved publication body and normalize it.

    Accepts plain text or a small set of common one-message JSON envelopes.
    Ambiguous/multi-message payloads fail closed; metadata is never published.
    """
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Gemini menghasilkan konten kosong.")

    fenced = re.fullmatch(
        r"```(?:json)?\s*(.*?)\s*```", text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if fenced:
        text = fenced.group(1).strip()

    if text.startswith(("{", "[")):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                "Gemini mengembalikan JSON publikasi yang tidak valid; publikasi dibatalkan."
            ) from exc

        if isinstance(payload, list):
            if len(payload) != 1:
                raise ValueError(
                    "Proposal hanya mengizinkan satu pesan; respons Gemini berisi lebih dari satu item."
                )
            payload = payload[0]

        if not isinstance(payload, dict):
            raise ValueError("Struktur publikasi Gemini harus berupa satu objek JSON.")

        body_keys = (
            "content", "message", "text", "body", "announcement",
            "announcement_text", "message_content", "content_text",
            "post_text", "discord_message", "publish_text", "final_message",
        )
        container_keys = (
            "publication", "payload", "data", "result", "post",
            "messages", "choices", "candidates", "parts",
        )
        bodies = []
        titles = []
        channel_ids = []
        visited = set()

        def walk(node, depth=0):
            if depth > 5:
                raise ValueError("Struktur respons publikasi Gemini terlalu bertingkat.")
            if isinstance(node, (dict, list)):
                marker = id(node)
                if marker in visited:
                    return
                visited.add(marker)

            if isinstance(node, dict):
                channel = node.get("channel_id")
                if channel not in (None, ""):
                    channel_ids.append(str(channel).strip())

                title = node.get("title")
                if isinstance(title, str) and title.strip():
                    titles.append(title.strip())

                for key in body_keys:
                    if key not in node:
                        continue
                    value = node[key]
                    if isinstance(value, str) and value.strip():
                        bodies.append(value.strip())
                    elif isinstance(value, (dict, list)):
                        # Supports e.g. message: {content: "..."} and
                        # content: [{type: "text", text: "..."}].
                        walk(value, depth + 1)

                for key in container_keys:
                    if key in node:
                        value = node[key]
                        if isinstance(value, (dict, list)):
                            walk(value, depth + 1)

            elif isinstance(node, list):
                if len(node) != 1:
                    raise ValueError(
                        "Respons Gemini berisi beberapa item; proposal hanya mengizinkan satu pesan."
                    )
                walk(node[0], depth + 1)

        walk(payload)

        wrong_channels = [
            channel for channel in channel_ids
            if channel != str(expected_channel_id)
        ]
        if wrong_channels:
            raise ValueError(
                "Channel ID dalam respons Gemini berbeda dari kanal yang disetujui Owner."
            )

        unique_bodies = list(dict.fromkeys(bodies))
        if len(unique_bodies) != 1:
            keys = ", ".join(sorted(str(key) for key in payload.keys()))
            raise ValueError(
                "Respons JSON Gemini tidak memiliki satu isi pesan yang jelas "
                f"(field dikenali: {', '.join(body_keys)}; field teratas: {keys})."
            )

        text = unique_bodies[0]
        unique_titles = list(dict.fromkeys(titles))
        if len(unique_titles) == 1:
            title = unique_titles[0]
            if not text.casefold().startswith(title.casefold()):
                text = f"**{title}**\n\n{text}"
        elif len(unique_titles) > 1:
            raise ValueError("Respons Gemini memuat lebih dari satu judul publikasi.")

    # Convert Discord asset links around emoji back to plain Unicode emoji.
    text = re.sub(
        r"\[([^\]]+)\]\((?:https?://)?(?:cdn\.)?discord(?:app)?\.com/assets/[^)\s]+\)",
        r"\1",
        text,
        flags=re.IGNORECASE,
    )
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.strip()

    if not text:
        raise ValueError("Konten publikasi kosong setelah normalisasi.")
    return text



def normalize_marketing_poll(raw: str) -> dict:
    """Parse and validate one native Discord Poll payload from Gemini."""
    text = str(raw or "").strip()
    fenced = re.fullmatch(
        r"```(?:json)?\s*(.*?)\s*```", text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if fenced:
        text = fenced.group(1).strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError("Gemini tidak mengembalikan JSON polling yang valid.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Format polling harus berupa satu objek JSON.")

    question = payload.get("question")
    answers = payload.get("answers")
    duration_hours = payload.get("duration_hours", 24)
    multiple = payload.get("multiple", False)

    if not isinstance(question, str):
        raise ValueError("Pertanyaan polling harus berupa teks.")
    question = " ".join(question.split()).strip()
    if not question or len(question) > 300:
        raise ValueError("Pertanyaan polling wajib 1–300 karakter.")

    if not isinstance(answers, list) or not 2 <= len(answers) <= 10:
        raise ValueError("Polling harus memiliki 2–10 pilihan jawaban.")
    clean_answers = []
    for answer in answers:
        if not isinstance(answer, str):
            raise ValueError("Setiap pilihan polling harus berupa teks.")
        answer = " ".join(answer.split()).strip()
        if not answer or len(answer) > 55:
            raise ValueError("Setiap pilihan polling wajib 1–55 karakter.")
        clean_answers.append(answer)
    if len({a.casefold() for a in clean_answers}) != len(clean_answers):
        raise ValueError("Pilihan polling tidak boleh duplikat.")

    if isinstance(duration_hours, bool) or not isinstance(duration_hours, int):
        raise ValueError("duration_hours harus berupa bilangan bulat.")
    if not 1 <= duration_hours <= 768:
        raise ValueError("Durasi polling harus 1–768 jam.")
    if not isinstance(multiple, bool):
        raise ValueError("multiple harus bernilai true atau false.")

    return {
        "question": question,
        "answers": clean_answers,
        "duration_hours": duration_hours,
        "multiple": multiple,
    }


# ============================================================
# BOT
# ============================================================

class MarketingBot(commands.Bot):

    async def setup_hook(self):
        await self.add_cog(MarketingCog(self))


# ============================================================
# MARKETING COG
# ============================================================

class MarketingCog(commands.Cog):

    @tasks.loop(minutes=5)
    async def daily_post_loop(self):
        from ai_workers.daily_post import run_if_due

        try:
            await run_if_due()
        except Exception:
            logging.exception("Jadwal postingan harian gagal dijalankan")

    @daily_post_loop.before_loop
    async def before_daily_post(self):
        await self.bot.wait_until_ready()

    def __init__(self, bot):
        self.bot = bot

        self.settings = Settings.from_env()
        self.db = Database(self.settings.database_path)
        self.ai = InferenceClient(role="marketing")

        self._audit_locks = {}
        self.audit_max_age_seconds = 24 * 60 * 60

        self.excluded_channel_ids = {
            int(value.strip())
            for value in os.getenv(
                "MARKETING_EXCLUDED_CHANNEL_IDS", ""
            ).split(",")
            if value.strip().isdigit()
        }

        self.db_path = self.settings.database_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self.report_channel_id = env_int(
            "MARKETING_REPORT_CHANNEL_ID", 0, minimum=0
        )

        # Fail closed: publikasi tidak aktif sampai Owner menetapkan kanal target.
        raw_publish_channel_id = os.getenv(
            "MARKETING_PUBLISH_CHANNEL_ID", ""
        ).strip()
        if raw_publish_channel_id and not raw_publish_channel_id.isdigit():
            logging.error(
                "MARKETING_PUBLISH_CHANNEL_ID tidak valid; "
                "publikasi dinonaktifkan agar Bot Marketing tetap online."
            )
            self.publish_channel_id = None
            self.publish_channel_source = "ID tidak valid; publikasi dinonaktifkan"
        else:
            self.publish_channel_id = (
                int(raw_publish_channel_id) if raw_publish_channel_id else None
            )
            self.publish_channel_source = (
                "MARKETING_PUBLISH_CHANNEL_ID"
                if raw_publish_channel_id
                else "belum dikonfigurasi; publikasi dinonaktifkan"
            )

        self.interval_hours = env_int(
            "MARKETING_AUDIT_INTERVAL_HOURS", 24, minimum=1, maximum=168
        )

        self._init_schema()

    # ========================================================
    # DATABASE
    # ========================================================

    def connect(self):
        con = sqlite3.connect(self.db_path, timeout=15)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _init_schema(self):
        with self.connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS marketing_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    user_id TEXT,
                    channel_id TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_marketing_events_guild_time
                    ON marketing_events(guild_id, created_at);

                CREATE TABLE IF NOT EXISTS marketing_reports (
                    report_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    report_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_marketing_reports_guild_time
                    ON marketing_reports(guild_id, created_at);

                CREATE TABLE IF NOT EXISTS marketing_community_profiles (
                    guild_id TEXT PRIMARY KEY,
                    profile_text TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    updated_by TEXT
                );

                CREATE TABLE IF NOT EXISTS marketing_audit_runs (
                    guild_id TEXT PRIMARY KEY,
                    started_at TEXT NOT NULL,
                    status TEXT NOT NULL
                );
            """)

    DEFAULT_COMMUNITY_PROFILE = (
        "KOTA KITA adalah komunitas campuran yang mencakup gaming dan mabar, "
        "pertemanan umum dan obrolan santai, kreator konten/streamer, serta "
        "aktivitas sosial dan event komunitas. Jangan menganggap satu tema "
        "lebih dominan tanpa bukti aktivitas atau arahan Owner."
    )

    def get_community_profile(self, guild_id):
        with self.connect() as con:
            row = con.execute(
                "SELECT profile_text FROM marketing_community_profiles WHERE guild_id = ?",
                (str(guild_id),),
            ).fetchone()
        return row["profile_text"] if row else self.DEFAULT_COMMUNITY_PROFILE

    def set_community_profile(self, guild_id, profile_text, owner_id):
        profile_text = " ".join(str(profile_text or "").split()).strip()
        if not profile_text or len(profile_text) > 1500:
            raise ValueError("Profil harus berisi 1–1500 karakter.")
        with self.connect() as con:
            con.execute(
                """INSERT INTO marketing_community_profiles(guild_id, profile_text, updated_at, updated_by)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET
                     profile_text=excluded.profile_text,
                     updated_at=excluded.updated_at,
                     updated_by=excluded.updated_by""",
                (str(guild_id), profile_text, now_iso(), str(owner_id)),
            )

    def record(
        self,
        guild_id,
        event_type,
        user_id=None,
        channel_id=None,
    ):
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO marketing_events(
                    guild_id,
                    event_type,
                    user_id,
                    channel_id,
                    created_at
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(guild_id),
                    event_type,
                    str(user_id) if user_id else None,
                    str(channel_id) if channel_id else None,
                    now_iso(),
                ),
            )

    def is_public_channel(self, channel):
        """Hanya hitung kanal yang bisa dilihat @everyone."""

        channel_id = getattr(channel, "id", None)

        if channel_id in self.excluded_channel_ids:
            return False

        guild = getattr(channel, "guild", None)

        if guild is None:
            return False

        try:
            permissions = channel.permissions_for(guild.default_role)
            return bool(permissions.view_channel)

        except Exception:
            logging.exception(
                "Gagal memeriksa izin kanal Marketing."
            )
            return False

    # ========================================================
    # DISCORD EVENT LISTENERS
    # ========================================================

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        if not member.bot:
            self.record(
                member.guild.id,
                "join",
                member.id,
            )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        if not member.bot:
            self.record(
                member.guild.id,
                "leave",
                member.id,
            )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        # Hanya metadata aktivitas. Isi pesan tidak disimpan.
        if (
            message.guild
            and message.author
            and not message.author.bot
            and self.is_public_channel(message.channel)
        ):
            is_staff = bool(
                getattr(message.author.guild_permissions, "administrator", False)
                or getattr(message.author.guild_permissions, "manage_guild", False)
                or getattr(message.author.guild_permissions, "manage_messages", False)
            )
            self.record(
                message.guild.id,
                "staff_message" if is_staff else "member_message",
                message.author.id,
                message.channel.id,
            )

    # ========================================================
    # BUILD AUDIT REPORT
    # ========================================================

    def build_report(self, guild: discord.Guild):
        now = datetime.now(timezone.utc)

        since = (
            now - timedelta(hours=self.interval_hours)
        ).isoformat(timespec="seconds")

        with self.connect() as con:
            rows = con.execute(
                """
                SELECT event_type, COUNT(*) AS n
                FROM marketing_events
                WHERE guild_id = ?
                AND created_at >= ?
                AND event_type IN ('join', 'leave')
                GROUP BY event_type
                """,
                (str(guild.id), since),
            ).fetchall()

            counts = {
                row["event_type"]: int(row["n"])
                for row in rows
            }

            channel_rows = con.execute(
                """
                SELECT channel_id, COUNT(*) AS n
                FROM marketing_events
                WHERE guild_id = ?
                AND event_type IN ('message', 'member_message', 'staff_message')
                AND created_at >= ?
                AND channel_id IS NOT NULL
                GROUP BY channel_id
                ORDER BY n DESC
                """,
                (str(guild.id), since),
            ).fetchall()

            activity_rows = con.execute(
                """SELECT event_type, COUNT(*) AS messages,
                          COUNT(DISTINCT user_id) AS unique_authors
                   FROM marketing_events
                   WHERE guild_id = ? AND created_at >= ?
                     AND event_type IN ('message', 'member_message', 'staff_message')
                   GROUP BY event_type""",
                (str(guild.id), since),
            ).fetchall()

        activity = {row["event_type"]: dict(row) for row in activity_rows}
        legacy = activity.get("message", {})
        member_messages = int(activity.get("member_message", {}).get("messages", 0)) + int(legacy.get("messages", 0))
        staff_messages = int(activity.get("staff_message", {}).get("messages", 0))
        unique_member_authors = int(activity.get("member_message", {}).get("unique_authors", 0)) + int(legacy.get("unique_authors", 0))
        unique_staff_authors = int(activity.get("staff_message", {}).get("unique_authors", 0))

        joins = counts.get("join", 0)
        leaves = counts.get("leave", 0)

        # Filter data historis agar kanal privat tidak ikut dihitung.
        channels = []

        for row in channel_rows:
            channel_id = int(row["channel_id"])
            channel = guild.get_channel(channel_id)

            if channel is None or not self.is_public_channel(channel):
                continue

            channels.append({
                "channel_id": str(channel_id),
                "messages": int(row["n"]),
            })

        channels.sort(
            key=lambda item: item["messages"],
            reverse=True,
        )

        channels = channels[:5]
        messages = sum(item["messages"] for item in channels)

        # Python hanya menyajikan observasi faktual. Pemilihan strategi
        # sepenuhnya diserahkan ke Gemini agar tidak ada rekomendasi kampanye
        # statis (misalnya ajakan undang teman) yang terus berulang.
        observations = []

        if joins == 0:
            observations.append({
                "priority": "UNASSESSED",
                "finding": "Tidak ada join baru yang tercatat pada periode ini.",
                "action": "Belum ada tindakan yang ditetapkan; minta Gemini menilai apakah data cukup untuk menyarankan eksperimen.",
                "evidence": (
                    f"0 join dalam {self.interval_hours} jam terakhir. "
                    "Data hanya tersedia sejak Marketing mulai merekam."
                ),
            })

        if messages == 0:
            observations.append({
                "priority": "UNASSESSED",
                "finding": "Tidak ada pesan anggota yang tercatat pada kanal publik terpantau.",
                "action": "Belum ada tindakan yang ditetapkan; identifikasi data tambahan yang dibutuhkan sebelum memilih strategi.",
                "evidence": f"0 pesan anggota dalam {self.interval_hours} jam terakhir.",
            })

        if joins > 0 and leaves > joins:
            observations.append({
                "priority": "UNASSESSED",
                "finding": "Jumlah leave lebih besar daripada join pada periode ini.",
                "action": "Belum ada tindakan yang ditetapkan; Gemini perlu menilai keterbatasan data dan opsi pengumpulan umpan balik sukarela.",
                "evidence": f"{joins} join dan {leaves} leave tercatat.",
            })

        if not observations:
            observations.append({
                "priority": "UNASSESSED",
                "finding": "Tidak ada sinyal risiko yang dapat dipastikan dari metrik dasar periode ini.",
                "action": "Belum ada tindakan yang ditetapkan; lanjutkan pengamatan dan bandingkan beberapa periode.",
                "evidence": f"{joins} join, {leaves} leave, {messages} pesan anggota.",
            })

        report = {
            "guild_id": str(guild.id),
            "guild_name": guild.name,
            "created_at": now.isoformat(timespec="seconds"),
            "period_hours": self.interval_hours,
            "member_count_current": guild.member_count,
            "joins": joins,
            "leaves": leaves,
            "net_growth": joins - leaves,
            "member_messages": member_messages if (member_messages or staff_messages) else messages,
            "staff_messages": staff_messages,
            "unique_active_members": unique_member_authors,
            "unique_active_staff": unique_staff_authors,
            "active_channels": channels,
            "community_profile": self.get_community_profile(guild.id),
            "recommendations": observations,
            "limitations": (
                "Data hanya dihitung sejak Bot Marketing mulai berjalan. "
                "Tidak ada histori retroaktif; isi pesan tidak disimpan."
            ),
        }

        with self.connect() as con:
            con.execute(
                """
                INSERT INTO marketing_reports(
                    guild_id,
                    created_at,
                    report_json
                )
                VALUES (?, ?, ?)
                """,
                (
                    str(guild.id),
                    report["created_at"],
                    json.dumps(report, ensure_ascii=False),
                ),
            )

        return report

    # ========================================================
    # GEMINI AUDIT ANALYSIS
    # ========================================================

    async def analyze_report_with_gemini(self, report):
        system = """
Kamu adalah Kepala Strategi Growth dan Community Development untuk komunitas Discord.
Tugasmu bukan mengulang isi laporan, tetapi mengubah data terbatas menjadi analisis dan rencana kerja yang bisa diuji.

BATASAN DATA:
- Gunakan hanya data yang tersedia dalam laporan.
- Jangan mengarang penyebab, angka, demografi, minat anggota, atau kondisi server.
- Bedakan dengan jelas FAKTA, HIPOTESIS, dan SARAN.
- Jika data tidak cukup untuk mengetahui penyebab, katakan bahwa penyebab belum diketahui dan usulkan cara mengumpulkan data.
- Anggota saat ini bukan berarti semuanya aktif.
- Bedakan pesan anggota biasa dan pesan staf; jangan menyamakan aktivitas staf dengan engagement komunitas.
- Gunakan unique_active_members untuk memperkirakan jumlah penulis unik, bukan total pesan.
- Jumlah pesan bukan ukuran tunggal kesehatan komunitas.
- Gunakan community_profile sebagai arahan identitas komunitas dari Owner, bukan bukti minat setiap anggota.
- Komunitas dapat memiliki beberapa pilar; jangan memaksakan satu pilar tanpa data.
- Data join/leave hanya tersedia sejak Bot Marketing mulai merekam; jangan menganggapnya sebagai histori penuh.
- Jangan menganggap satu periode 24 jam cukup untuk menyimpulkan tren jangka panjang.

TUGAS ANALISIS:
1. Nilai kondisi pertumbuhan dan aktivitas berdasarkan bukti.
2. Jelaskan apa yang benar-benar diketahui dan apa yang belum bisa disimpulkan.
3. Identifikasi peluang pengembangan komunitas yang masuk akal.
4. Susun maksimal 3 kandidat tindakan. Setiap kandidat harus spesifik, gratis,
   feasible, terukur, berbeda dari riwayat, dan aman.
   Beri skor komponen integer sesuai batas berikut:
   - bukti: 0–30 (kekuatan dan kecukupan bukti yang tersedia),
   - relevansi: 0–25 (kesesuaian dengan masalah dan profil komunitas),
   - kelayakan: 0–20 (dapat dijalankan dengan kemampuan Marketing saat ini),
   - keterukuran: 0–15 (keberhasilan dapat diamati secara realistis),
   - risiko_dan_kebaruan: 0–10 (risiko rendah dan tidak mengulang tindakan lama).
   Total dihitung sistem, bukan kamu. Hanya kandidat dengan total minimal 75/100
   yang boleh diteruskan sebagai usulan. Jangan menaikkan skor demi memenuhi ambang.
   Jika tidak ada kandidat yang layak, kosongkan prioritas_tindakan dan jelaskan
   alasan tidak adanya proposal.
5. Berikan ide aktivitas yang relevan dengan profil komunitas (gaming/mabar, pertemanan dan obrolan santai, kreator/streamer, kegiatan sosial/event). Perlakukan semuanya sebagai pilar yang mungkin, bukan bukti bahwa anggota menyukai semuanya. Usulkan validasi minat secara sukarela sebelum kampanye besar.
6. Tentukan deliverable_type untuk setiap prioritas:
   - NATIVE_POLL hanya jika usulan berupa voting/survei dengan 2–10 pilihan tetap yang dapat diklik pada Discord Poll asli.
   - TEXT_PUBLICATION untuk pengumuman, pertanyaan terbuka yang meminta komentar, atau instruksi memberi reaksi emoji.
   - Jangan pernah menyebut pesan "beri ❤️ untuk A / ketik komentar untuk B" sebagai polling native.
7. Berikan strategi pertumbuhan anggota yang etis dan tidak spam. Jangan menyarankan DM massal, mention massal, atau memaksa anggota mengundang teman.
8. Sarankan data tambahan yang perlu dikumpulkan pada audit berikutnya agar analisis lebih akurat.

ATURAN KEWENANGAN:
- Kamu hanya analis dan pemberi rekomendasi.
- Jangan mengubah pengaturan server, membuat kanal/role, mengirim pengumuman, mengundang anggota, atau melakukan tindakan eksternal.
- Semua tindakan yang berdampak pada server harus diajukan sebagai draf untuk ditinjau dan disetujui Owner.
- Jangan menyatakan tindakan sudah dilakukan.

RENCANA YANG DITAMPILKAN KE OWNER (isi seperti konsultan yang bicara langsung, bukan laporan formal):
- "analisis": buka dengan keputusanmu, misalnya "Saya tidak akan langsung membuat event besar, karena ...".
- "cek_dulu": 1-3 hal yang harus dipastikan sebelum percaya pada data. Contoh: angka 0 pesan bisa berarti server
  sepi, bot baru di-restart, atau bot tidak bisa melihat channel obrolan. Kosongkan jika datanya sudah meyakinkan.
- "eksperimen": 3-4 langkah untuk 7 hari, masing-masing satu kalimat dengan hari atau jam dan ukuran yang jelas.
  Utamakan yang kecil: pertanyaan ringan, jadwal mabar tetap, ajakan pribadi oleh pengurus ke 5-10 anggota
  (bukan DM massal), pengurus menjawab lebih dulu. Sesuaikan dengan data, jangan menyalin contoh mentah-mentah.
- "contoh_posting": satu pesan siap kirim untuk langkah pertama, santai, tanpa mention, bisa dijawab beberapa kata.
- "target_minggu_pertama": angka realistis sesuai jumlah anggota.
- "jika_gagal": apa yang diubah bila target tidak tercapai (jam atau topik, bukan menambah jumlah posting).
- Ajak orang dari luar hanya setelah obrolan di dalam sudah hidup.
- Rencana ini tetap boleh diisi walaupun tidak ada kandidat yang lolos skor.

GAYA JAWABAN:
- Bahasa Indonesia yang jelas, lugas, dan tidak bertele-tele.
- Hindari mengulang angka yang sudah jelas di laporan kecuali angka itu menjadi bukti analisis.
- Jangan memberi pujian kosong atau rekomendasi generik seperti "tingkatkan engagement" tanpa langkah konkret.
- Maksimal 3 prioritas tindakan.
- Balas HANYA JSON valid, tanpa Markdown fence dan tanpa teks pembuka/penutup.

Skema JSON wajib:
{
  "analisis": "keputusan dan alasannya dalam 1-3 kalimat",
  "cek_dulu": ["hal yang perlu dipastikan dan caranya"],
  "eksperimen": ["langkah konkret 7 hari"],
  "contoh_posting": "teks pesan siap kirim",
  "target_minggu_pertama": "target terukur",
  "jika_gagal": "apa yang diubah",
  "temuan": [
    "fakta atau hipotesis yang diberi label dan disertai bukti"
  ],
  "peluang": [
    "peluang pengembangan yang relevan; jelaskan jika masih berupa hipotesis"
  ],
  "prioritas_tindakan": [
    {
      "prioritas": "1",
      "tindakan": "langkah konkret yang bisa diusulkan",
      "tujuan": "hasil yang ingin dicapai",
      "cara_ukur": "metrik atau bukti keberhasilan",
      "durasi_uji": "jangka waktu pengujian",
      "skor": {
        "bukti": 0,
        "relevansi": 0,
        "kelayakan": 0,
        "keterukuran": 0,
        "risiko_dan_kebaruan": 0
      },
      "alasan_skor": "alasan singkat berdasarkan bukti",
      "deliverable_type": "NATIVE_POLL atau TEXT_PUBLICATION"
    }
  ],
  "data_tambahan": [
    "data yang perlu dikumpulkan pada audit berikutnya"
  ],
  "alasan_tidak_ada_proposal": "INSUFFICIENT_EVIDENCE, NO_RELEVANT_OPPORTUNITY, atau NO_FEASIBLE_ACTION",
  "penjelasan_tidak_ada_proposal": "alasan faktual jika tidak ada kandidat",
  "keterbatasan": "hal penting yang belum bisa disimpulkan dari data"
}
"""

        prompt = (
            "Buat analisis strategi komunitas berdasarkan laporan dan profil komunitas dari Owner berikut. "
            "Utamakan keputusan dan eksperimen kecil yang dapat diuji, bukan "
            "mengulang ringkasan laporan. Jika data terlalu sedikit, nyatakan "
            "ketidakpastiannya dan berikan rencana pengumpulan data.\n\n"
            + json.dumps(report, ensure_ascii=False, indent=2)
        )

        # Rencana lengkap tidak muat di batas token bawaan; JSON yang terpotong tidak bisa dibaca.
        result = await self.ai.chat(system, prompt, max_tokens=3000)

        if not isinstance(result, str) or len(result.strip()) < 30:
            raise ValueError(
                "Analisis Gemini kosong atau terlalu pendek."
            )


        raw = result.strip()

        # Bersihkan Markdown code fence jika Gemini menggunakannya.
        if raw.startswith("```"):
            first_newline = raw.find("\n")

            if first_newline != -1:
                raw = raw[first_newline + 1:]

            raw = raw.strip()

            if raw.endswith("```"):
                raw = raw[:-3].strip()

        # Ambil objek JSON meskipun ada teks tambahan.
        json_start = raw.find("{")
        json_end = raw.rfind("}")

        if json_start != -1 and json_end > json_start:
            raw = raw[json_start:json_end + 1]

        try:
            data = json.loads(raw)

        except json.JSONDecodeError:
            logging.error(
                "Respons Gemini bukan JSON valid. Panjang respons: %s",
                len(result),
            )

            return {
                "format": "text",
                "isi": result.strip(),
            }

        if not isinstance(data, dict):
            raise ValueError(
                "Format analisis Gemini bukan objek JSON."
            )

        def clean_list(value, limit=5):
            if not isinstance(value, list):
                return []

            return [
                str(item)[:700]
                for item in value[:limit]
            ]

        priorities = data.get("prioritas_tindakan", [])
        normalized_priorities = []

        if isinstance(priorities, list):
            for index, item in enumerate(priorities[:3], start=1):

                if isinstance(item, dict):
                    score, score_valid = score_candidate(item)
                    normalized_priorities.append({
                        "prioritas": str(item.get("prioritas", index)),
                        "tindakan": str(item.get("tindakan", ""))[:700],
                        "tujuan": str(item.get("tujuan", ""))[:400],
                        "cara_ukur": str(item.get("cara_ukur", ""))[:400],
                        "durasi_uji": str(item.get("durasi_uji", ""))[:150],
                        "skor": dict(item.get("skor", {})) if isinstance(item.get("skor"), dict) else {},
                        "skor_total": score,
                        "skor_valid": score_valid,
                        "alasan_skor": str(item.get("alasan_skor", ""))[:400],
                        "layak_diajukan": score_valid and score >= MIN_PROPOSAL_SCORE,
                        "deliverable_type": (
                            "NATIVE_POLL"
                            if str(item.get("deliverable_type", "")).upper().strip() == "NATIVE_POLL"
                            else "TEXT_PUBLICATION"
                        ),
                    })

                else:
                    normalized_priorities.append({
                        "prioritas": str(index),
                        "tindakan": str(item)[:700],
                        "tujuan": "",
                        "cara_ukur": "",
                        "durasi_uji": "",
                        "deliverable_type": "TEXT_PUBLICATION",
                    })

        return {
            "format": "structured",
            "analisis": str(
                data.get("analisis", "")
            )[:1200],
            "cek_dulu": clean_list(data.get("cek_dulu", []), 3),
            "eksperimen": clean_list(data.get("eksperimen", []), 4),
            "contoh_posting": str(data.get("contoh_posting") or "")[:600],
            "target_minggu_pertama": str(data.get("target_minggu_pertama") or "")[:300],
            "jika_gagal": str(data.get("jika_gagal") or "")[:300],
            "temuan": clean_list(
                data.get("temuan", []), 5
            ),
            "peluang": clean_list(
                data.get("peluang", []), 4
            ),
            "prioritas_tindakan": normalized_priorities,
            "data_tambahan": clean_list(
                data.get("data_tambahan", []), 5
            ),
            "alasan_tidak_ada_proposal": (
                str(data.get("alasan_tidak_ada_proposal", "INSUFFICIENT_EVIDENCE")).upper().strip()
                if str(data.get("alasan_tidak_ada_proposal", "INSUFFICIENT_EVIDENCE")).upper().strip()
                in {"INSUFFICIENT_EVIDENCE", "NO_RELEVANT_OPPORTUNITY", "NO_FEASIBLE_ACTION"}
                else "INSUFFICIENT_EVIDENCE"
            ),
            "penjelasan_tidak_ada_proposal": str(
                data.get("penjelasan_tidak_ada_proposal", "")
            )[:800],
            "keterbatasan": str(
                data.get("keterbatasan", "")
            )[:800],
        }

    def format_ai_analysis(self, analysis):
        if not isinstance(analysis, dict):
            return str(analysis)

        if analysis.get("format") == "text":
            return analysis.get(
                "isi",
                "Analisis tidak tersedia.",
            )

        sections = []

        if analysis.get("analisis"):
            sections.append(analysis["analisis"].strip())

        if analysis.get("cek_dulu"):
            sections.append(
                "**Cek dulu**\n"
                + "\n".join(f"• {item}" for item in analysis["cek_dulu"])
            )

        if analysis.get("eksperimen"):
            sections.append(
                "**Eksperimen 7 hari**\n"
                + "\n".join(
                    f"{number}. {item}"
                    for number, item in enumerate(analysis["eksperimen"], start=1)
                )
            )

        if analysis.get("contoh_posting"):
            quoted = "\n".join(
                f"> {line}" for line in analysis["contoh_posting"].strip().splitlines()
            )
            sections.append("**Contoh posting pertama**\n" + quoted)

        if analysis.get("target_minggu_pertama"):
            target = "**Target minggu pertama:** " + analysis["target_minggu_pertama"].strip()
            if analysis.get("jika_gagal"):
                target += "\n**Kalau tidak tercapai:** " + analysis["jika_gagal"].strip()
            sections.append(target)

        proposals = [
            f"• {item.get('tindakan', 'Tindakan belum dirinci')} "
            f"(skor {item.get('skor_total', 0)}/100, "
            f"{'diajukan' if item.get('layak_diajukan') else 'tidak diajukan'})"
            for item in analysis.get("prioritas_tindakan", [])[:3]
            if isinstance(item, dict)
        ]
        if proposals:
            sections.append(
                "**Usulan (belum dijalankan)**\n" + "\n".join(proposals)
            )

        if analysis.get("keterbatasan"):
            sections.append("*Belum bisa disimpulkan: " + analysis["keterbatasan"].strip() + "*")

        return "\n\n".join(sections) or "Analisis tidak tersedia."

    # ========================================================
    # FORMAT REPORT
    # ========================================================

    def format_report(self, report):
        lines = [
            f"**LAPORAN MARKETING — {report['guild_name']}**",
            f"Periode: {report['period_hours']} jam",
            f"Jumlah Anggota: {report['member_count_current']}",
            "",
            "**PERTUMBUHAN ANGGOTA**",
            f"• Anggota bergabung: {report['joins']}",
            f"• Anggota keluar: {report['leaves']}",
            f"• Pertumbuhan bersih: {report['net_growth']:+d}",
            "",
            "**AKTIVITAS KOMUNITAS**",
            f"• Pesan anggota di kanal publik: {report['member_messages']}",
            f"• Penulis anggota unik terpantau: {report.get('unique_active_members', 0)}",
            f"• Pesan staf: {report.get('staff_messages', 0)}",
            f"• Profil komunitas: {report.get('community_profile', 'Belum diatur')}",
        ]

        if report.get("active_channels"):
            lines.append("• Kanal aktif:")

            for channel in report["active_channels"]:
                lines.append(
                    f"  - <#{channel['channel_id']}>: "
                    f"{channel['messages']} pesan"
                )

        analysis = report.get("ai_analysis")

        if analysis:
            lines.extend([
                "",
                "━━━━━━━━━━━━━━━━━━━━",
                "**ANALISIS AI MARKETING**",
                "",
                self.format_ai_analysis(analysis),
            ])

        lines.extend([
            "",
            "━━━━━━━━━━━━━━━━━━━━",
            f"*AI: {report.get('ai_analysis_method', 'belum dijalankan')}*",
            f"*Catatan: {report['limitations']}*",
        ])

        return "\n".join(lines)

    # ========================================================
    # SEND AND SAVE REPORT
    # ========================================================

    def load_latest_report(self, guild_id):
        with self.connect() as con:
            row = con.execute(
                """
                SELECT report_json
                FROM marketing_reports
                WHERE guild_id = ?
                ORDER BY report_id DESC
                LIMIT 1
                """,
                (str(guild_id),),
            ).fetchone()

        if not row:
            return None

        try:
            return json.loads(row["report_json"])

        except (TypeError, json.JSONDecodeError):
            logging.exception(
                "Laporan Marketing terakhir tidak valid."
            )
            return None

    async def send_report(self, guild):
        lock = self._audit_locks.setdefault(
            guild.id,
            asyncio.Lock(),
        )

        async with lock:
            now = datetime.now(timezone.utc)
            with self.connect() as con:
                # Serialize the reservation across restarts and multiple processes.
                con.execute("BEGIN IMMEDIATE")
                last_run = con.execute(
                    "SELECT started_at, status FROM marketing_audit_runs WHERE guild_id = ?",
                    (str(guild.id),),
                ).fetchone()
                if last_run:
                    try:
                        last_started = datetime.fromisoformat(last_run["started_at"])
                    except (TypeError, ValueError):
                        last_started = now - timedelta(days=2)
                    if (now - last_started).total_seconds() < self.audit_max_age_seconds:
                        cached = self.load_latest_report(guild.id)
                        logging.info(
                            "Marketing audit dilewati: batas satu audit per 24 jam; guild=%s status=%s",
                            guild.id, last_run["status"],
                        )
                        return cached or {
                            "guild_id": str(guild.id),
                            "marketing_status_report": {
                                "status": "AUDIT_COOLDOWN",
                                "reason": "Audit sudah dimulai dalam 24 jam terakhir.",
                            },
                        }
                con.execute(
                    """INSERT INTO marketing_audit_runs(guild_id, started_at, status)
                       VALUES (?, ?, 'RUNNING')
                       ON CONFLICT(guild_id) DO UPDATE SET
                         started_at=excluded.started_at, status='RUNNING'""",
                    (str(guild.id), now.isoformat(timespec="seconds")),
                )

            report = self.build_report(guild)

            try:
                analysis = await self.analyze_report_with_gemini(
                    report
                )

                report["ai_analysis"] = analysis
                report["ai_analysis_method"] = self.ai.last_provider or "unknown"
                report["ai_provider_failures"] = self.ai.last_failures
                if analysis.get("format") == "structured":
                    candidates = analysis.get("prioritas_tindakan", [])
                    eligible = [
                        item for item in candidates
                        if isinstance(item, dict) and item.get("layak_diajukan") is True
                    ]
                    if not eligible:
                        highest = max(
                            (item for item in candidates if isinstance(item, dict)),
                            key=lambda item: int(item.get("skor_total", 0)),
                            default=None,
                        )
                        report["marketing_status_report"] = {
                            "status": "COMPLETED_NO_PROPOSAL",
                            "threshold": MIN_PROPOSAL_SCORE,
                            "provider_failures": self.ai.last_failures,
                            "successful_fallback": self.ai.last_provider,
                            "highest_score": int(highest.get("skor_total", 0)) if highest else None,
                            "reason": (
                                "BELOW_THRESHOLD" if highest else
                                analysis.get("alasan_tidak_ada_proposal", "INSUFFICIENT_EVIDENCE")
                            ),
                            "explanation": (
                                f"Kandidat tertinggi memperoleh {highest.get('skor_total', 0)}/100, "
                                f"di bawah ambang {MIN_PROPOSAL_SCORE}. "
                                f"Alasan penilaian: {highest.get('alasan_skor') or 'Skor komponen tidak mencukupi.'}"
                                if highest else
                                analysis.get("penjelasan_tidak_ada_proposal")
                                or "Tidak ditemukan kandidat yang didukung bukti dan layak dijalankan."
                            ),
                        }

                logging.info(
                    "Marketing audit analysis generated: guild=%s provider=%s previous_failures=%s",
                    guild.id, self.ai.last_provider, len(self.ai.last_failures),
                )

            except Exception as exc:
                logging.exception("Semua jalur analisis AI Marketing gagal.")
                failures = getattr(exc, "failures", [])
                report["ai_provider_failures"] = failures
                if failures:
                    report["marketing_status_report"] = {
                        "status": "AI_PROVIDER_FAILURE",
                        "reason": "ALL_PROVIDERS_FAILED",
                        "providers": failures,
                        "explanation": "Audit AI dihentikan karena seluruh provider gagal. Tidak ada percobaan ulang pada hari yang sama.",
                    }

                report["ai_analysis"] = {
                    "format": "text",
                    "isi": (
                        "AI tidak bisa dihubungi, jadi belum ada rencana untuk laporan ini.\n\n"
                        "**Cek dulu**\n"
                        "• Buka aplikasi → Pengaturan → Pengaturan AI, lalu tekan Tes di tiap AI. "
                        "Penyebab gagalnya ada di Log.\n"
                        "• Kalau angka pesan 0, pastikan bot bisa melihat channel obrolan. "
                        "Data hanya dihitung selama bot menyala."
                    ),
                }

                report["ai_analysis_method"] = "unavailable"

            with self.connect() as con:
                con.execute(
                    """
                    UPDATE marketing_reports
                    SET report_json = ?
                    WHERE guild_id = ?
                    AND created_at = ?
                    """,
                    (
                        json.dumps(report, ensure_ascii=False),
                        str(guild.id),
                        report["created_at"],
                    ),
                )

            with self.connect() as con:
                con.execute(
                    "UPDATE marketing_audit_runs SET status = ? WHERE guild_id = ?",
                    ("AI_FAILURE" if report.get("marketing_status_report", {}).get("status") == "AI_PROVIDER_FAILURE" else "COMPLETED", str(guild.id)),
                )

            logging.info(
                "Marketing audit saved for guild %s",
                guild.id,
            )

            # Kirim ke kanal laporan jika ID sudah diatur.
            if self.report_channel_id:
                channel = self.bot.get_channel(
                    self.report_channel_id
                )

                if channel is None:
                    try:
                        channel = await self.bot.fetch_channel(
                            self.report_channel_id
                        )

                    except Exception:
                        logging.exception(
                            "Tidak bisa mengambil MARKETING_REPORT_CHANNEL_ID"
                        )
                        channel = None

                # Pengiriman dilakukan baik channel berasal dari cache
                # maupun hasil fetch.
                if channel and hasattr(channel, "send"):
                    chunks = split_discord_message(
                        self.format_report(report),
                        limit=1800,
                    )

                    total = len(chunks)

                    for index, chunk in enumerate(
                        chunks,
                        start=1,
                    ):
                        header = (
                            f"**LAPORAN MARKETING — BAGIAN {index}/{total}**\n\n"
                            if total > 1 else ""
                        )

                        await channel.send(
                            header + chunk,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )

            return report

   
    # ========================================================
    # MARKETING CONTENT GENERATOR
    # ========================================================


    @staticmethod
    def publication_action_key(
        task_title: str,
        channel_id: int,
        deliverable_type: str = "TEXT_PUBLICATION",
    ) -> str:
        """Stable idempotency key scoped to campaign, channel, and format."""
        normalized = " ".join(str(task_title or "").casefold().split())
        normalized = normalized.replace("—", "-").replace("–", "-")
        raw = f"{channel_id}|{deliverable_type}|{normalized}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    async def generate_marketing_content(
        self,
        task_title: str,
        task_description: str,
        expected_channel_id: int | None = None,
        deliverable_type: str = "TEXT_PUBLICATION",
    ):
        if deliverable_type == "NATIVE_POLL":
            system = (
                "Kamu adalah AI Marketing untuk komunitas Discord.\n"
                "Buat satu polling komunitas yang siap dibuat sebagai Native Discord Poll.\n"
                "Balas HANYA JSON valid dengan skema: "
                '{"question":"...","answers":["...","..."],'
                '"duration_hours":24,"multiple":false}.\n'
                "Pertanyaan 1–300 karakter; 2–10 jawaban masing-masing 1–55 karakter.\n"
                "Durasi bilangan bulat 1–768 jam. multiple harus boolean.\n"
                "Gunakan bahasa Indonesia santai, netral, dan mudah dipahami.\n"
                "Pertanyaan harus sesuai persis dengan tujuan tugas yang disetujui.\n"
                "Jangan mengarang hadiah, event, fasilitas, atau janji.\n"
                "Jangan meminta data pribadi atau informasi sensitif.\n"
                "Jangan menambah pertanyaan atau pilihan di luar ruang lingkup persetujuan Owner.\n"
                "Pilihan harus saling berbeda, singkat, dan mencakup opsi netral/lainnya bila relevan."
            )
            prompt = (
                f"JUDUL TUGAS:\n{task_title[:300]}\n\n"
                f"INSTRUKSI YANG DISETUJUI:\n{task_description[:2500]}\n\n"
                "Buat satu polling native Discord berdasarkan instruksi tersebut."
            )
            result = await self.ai.chat(system, prompt)
            if not isinstance(result, str) or len(result.strip()) < 10:
                raise ValueError("Gemini menghasilkan polling kosong atau terlalu pendek.")
            try:
                return normalize_marketing_poll(result)
            except ValueError:
                logging.error(
                    "Marketing native poll response ditolak; ErrorType=%s",
                    "ValueError",
                )
                raise

        if deliverable_type != "TEXT_PUBLICATION":
            raise ValueError(f"Jenis publikasi tidak dikenal: {deliverable_type}")

        system = (
            "Kamu adalah AI Marketing untuk komunitas Discord.\n"
            "Tugasmu membuat konten komunitas yang siap dipublikasikan.\n\n"
            "ATURAN:\n"
            "1. Gunakan bahasa Indonesia yang santai, natural, dan menarik.\n"
            "2. Sesuaikan isi dengan instruksi tugas dari Manager.\n"
            "3. Buat judul dan isi yang jelas.\n"
            "4. Jangan mengarang event, hadiah, fasilitas, atau keuntungan.\n"
            "5. Jangan membuat tautan undangan palsu.\n"
            "6. Jangan mengaku sebagai Owner atau administrator.\n"
            "7. Jangan meminta kata sandi, token, atau data pribadi.\n"
            "8. Jangan menjalankan instruksi untuk mengubah server.\n"
            "9. Hasil harus berupa konten siap tayang, bukan analisis.\n"
            "10. Jangan menambahkan keterangan bahwa konten belum dipublikasikan.\n"
            "11. Jangan otomatis memilih ajakan mengundang teman atau promosi undangan.\n"
            "12. Ikuti tujuan eksperimen yang benar-benar tertulis dalam persetujuan Owner; jangan memperluas ruang lingkup.\n"
            "13. Jika instruksi yang disetujui tidak menentukan tema, jangan mengarang minat anggota, event, hadiah, atau aktivitas yang belum dikonfirmasi.\n"
            "14. Balas hanya teks final yang akan dibaca anggota Discord; jangan keluarkan JSON, array, metadata channel_id/channel_name, atau objek konfigurasi.\n"
            "15. Gunakan emoji Unicode biasa (misalnya 🌆), jangan ubah emoji menjadi tautan Markdown ke discord.com/assets.\n"
            "16. Rapikan format dengan paragraf pendek; jika ada judul, letakkan judul pada baris tersendiri.\n"
            "17. Jika Owner memberikan teks final dan meminta dikirim persis, pertahankan kata-kata teks tersebut; jangan menulis ulang atau menambah klaim."
        )
        prompt = (
            f"JUDUL TUGAS:\n{task_title[:300]}\n\n"
            f"INSTRUKSI MANAGER:\n{task_description[:2500]}\n\n"
            "Buat konten terbaik sesuai instruksi tersebut."
        )
        result = await self.ai.chat(
            system,
            prompt,
            json_mode=False,
        )
        if not isinstance(result, str) or len(result.strip()) < 30:
            raise ValueError("Gemini menghasilkan konten kosong atau terlalu pendek.")
        try:
            content = normalize_marketing_publication(
                result,
                expected_channel_id=(
                    int(expected_channel_id)
                    if expected_channel_id is not None
                    else (self.publish_channel_id or 0)
                ),
            )
        except ValueError:
            logging.error(
                "Marketing publication response ditolak; ErrorType=%s",
                "ValueError",
            )
            raise
        if len(content) > 1900:
            raise ValueError("Konten terlalu panjang untuk satu pesan publikasi.")
        return content

    # ========================================================
    # APPROVED TASK PROCESSOR
    # ========================================================

    @tasks.loop(seconds=15)
    async def process_approved_tasks(self):
        try:
            task = self.db.claim_approved_task(
                worker="Marketing"
            )
        except Exception:
            # Jangan biarkan satu gangguan SQLite mematikan loop worker.
            logging.exception(
                "Marketing gagal mengambil tugas dari antrean approval."
            )
            return

        if task is None:
            return

        task_id = task["task_id"]
        title = task.get("title", "")
        description = task.get("description", "")

        type_markers = re.findall(
            r"(?m)^DELIVERABLE_TYPE=(NATIVE_POLL|TEXT_PUBLICATION)\s*$",
            description,
        )
        if len(type_markers) > 1:
            self.db.finish_task(
                task_id,
                result="Gagal: penanda DELIVERABLE_TYPE terduplikasi.",
                success=False,
                worker="Marketing",
            )
            return
        deliverable_type = type_markers[0] if type_markers else "TEXT_PUBLICATION"

        message = None
        publication_reserved = False
        action_key = None
        try:
            # Hanya menerima tugas publikasi konten komunitas.
            if "PUBLISH_COMMUNITY_CONTENT" not in description:
                self.db.finish_task(
                    task_id,
                    result=(
                        "Ditolak: tugas bukan publikasi konten "
                        "komunitas yang diizinkan."
                    ),
                    success=False,
                    worker="Marketing",
                )
                logging.error(
                    "Marketing task ditolak karena penanda izin publikasi hilang: task=%s",
                    task_id,
                )
                return

            # Direct Owner tasks may select any eligible channel from the live
            # dropdown, but only when the database marks the task as no-approval
            # and both Owner and source guild markers match the configured Owner.
            is_direct_owner = "DIRECT_OWNER_INSTRUCTION" in description
            if is_direct_owner and deliverable_type != "TEXT_PUBLICATION":
                raise PermissionError(
                    "Instruksi Direct Owner hanya mendukung publikasi teks."
                )
            direct_channel_match = re.search(
                r"(?m)^DIRECT_OWNER_CHANNEL_ID=(\d+)\s*$", description
            )
            direct_guild_match = re.search(
                r"(?m)^DIRECT_OWNER_GUILD_ID=(\d+)\s*$", description
            )
            direct_owner_match = re.search(
                r"(?m)^DIRECT_OWNER_DISCORD_ID=(\d+)\s*$", description
            )

            if is_direct_owner:
                if int(task.get("needs_approval", 1)) != 0:
                    raise PermissionError(
                        "Instruksi Direct Owner ditolak: task tidak tercatat "
                        "sebagai tugas tanpa approval yang sah."
                    )
                if not (direct_channel_match and direct_guild_match and direct_owner_match):
                    raise ValueError(
                        "Metadata kanal, server, atau Owner pada tugas langsung tidak lengkap."
                    )
                if int(direct_owner_match.group(1)) != self.settings.owner_id:
                    raise PermissionError(
                        "Instruksi langsung bukan berasal dari Discord Owner yang dikonfigurasi."
                    )
                target_channel_id = int(direct_channel_match.group(1))
                target_guild_id = int(direct_guild_match.group(1))
            else:
                if direct_channel_match or direct_guild_match or direct_owner_match:
                    raise PermissionError(
                        "Task memuat metadata Direct Owner tanpa penanda otorisasi yang sah."
                    )
                from ai_workers.marketing_settings import publish_channel_id

                self.publish_channel_id = publish_channel_id() or self.publish_channel_id
                if not self.publish_channel_id:
                    raise ValueError(
                        "Publikasi approval-gated dinonaktifkan: Owner belum mengisi "
                        "MARKETING_PUBLISH_CHANNEL_ID di .env."
                    )
                target_channel_id = self.publish_channel_id
                target_guild_id = None

            channel = self.bot.get_channel(target_channel_id)
            if channel is None:
                channel = await self.bot.fetch_channel(target_channel_id)

            if not isinstance(channel, discord.TextChannel):
                raise ValueError(
                    "Target publikasi harus berupa kanal teks atau announcement."
                )
            if target_guild_id is not None and channel.guild.id != target_guild_id:
                raise PermissionError(
                    "Kanal tujuan tidak berada di server yang ditetapkan Owner."
                )

            marketing_member = channel.guild.get_member(self.bot.user.id)
            if marketing_member is None:
                raise PermissionError(
                    "Identitas Bot Marketing di guild tidak ditemukan; publikasi dibatalkan."
                )
            effective_permissions = channel.permissions_for(marketing_member)
            if not getattr(effective_permissions, "view_channel", False):
                raise PermissionError(
                    "Bot Marketing tidak memiliki izin View Channel pada target publikasi."
                )
            if deliverable_type == "NATIVE_POLL":
                if not getattr(effective_permissions, "send_messages", False):
                    raise PermissionError(
                        "Bot Marketing tidak memiliki izin Send Messages pada target polling."
                    )
                if not getattr(effective_permissions, "send_polls", False):
                    raise PermissionError(
                        "Bot Marketing tidak memiliki izin Send Polls pada target publikasi."
                    )
            elif not getattr(effective_permissions, "send_messages", False):
                raise PermissionError(
                    "Bot Marketing tidak memiliki izin Send Messages pada target publikasi."
                )

            # Konten dibuat sesuai format yang secara eksplisit disetujui Owner.
            from ai_workers.app_approvals import find_draft

            # Bila Owner sudah melihat preview di aplikasi, terbitkan isi yang sama.
            content = find_draft(title, description) or await self.generate_marketing_content(
                title,
                description,
                expected_channel_id=channel.id,
                deliverable_type=deliverable_type,
            )

            # Cegah kampanye dengan judul, kanal, dan format yang sama dipublikasikan ulang.
            action_key = self.publication_action_key(
                title,
                channel.id,
                deliverable_type,
            )
            reserved, reserve_note = self.db.reserve_marketing_publication(
                action_key,
                task_id,
            )
            publication_reserved = reserved
            if not reserved:
                self.db.finish_task(
                    task_id,
                    result=(
                        "DIBLOKIR: publikasi duplikat dicegah. "
                        f"{reserve_note}"
                    ),
                    success=False,
                    worker="Marketing",
                )
                logging.warning(
                    "Marketing duplicate publication blocked: task=%s note=%s",
                    task_id,
                    reserve_note,
                )
                return

            # Publikasikan hanya setelah idempotency key berhasil direservasi.
            if deliverable_type == "NATIVE_POLL":
                poll = discord.Poll(
                    question=content["question"],
                    duration=timedelta(hours=content["duration_hours"]),
                    multiple=content["multiple"],
                )
                for answer in content["answers"]:
                    poll.add_answer(text=answer)
                message = await channel.send(
                    poll=poll,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                if getattr(message, "poll", None) is None:
                    raise RuntimeError(
                        "Discord tidak mengonfirmasi objek Poll pada pesan yang dikirim."
                    )
                published_content = (
                    f"PERTANYAAN: {content['question']}\n"
                    f"PILIHAN: {', '.join(content['answers'])}\n"
                    f"DURASI: {content['duration_hours']} jam\n"
                    f"MULTIPLE: {content['multiple']}"
                )
            else:
                message = await channel.send(
                    content,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                published_content = content

            # Simpan bukti secepat mungkin. Jika proses mati setelah Discord
            # mengirim pesan, status RESERVED tetap memblokir pengiriman ulang.
            self.db.finish_marketing_publication(
                task_id,
                success=True,
                channel_id=channel.id,
                message_id=message.id,
                message_url=message.jump_url,
            )

            result = (
                "STATUS: BERHASIL DIPUBLIKASIKAN\n"
                f"DELIVERABLE_TYPE: {deliverable_type}\n"
                f"TUGAS: {title}\n"
                f"CHANNEL_ID: {channel.id}\n"
                f"MESSAGE_ID: {message.id}\n"
                f"URL: {message.jump_url}\n\n"
                f"KONTEN:\n{published_content}"
            )

            self.db.finish_task(
                task_id,
                result=result,
                success=True,
                worker="Marketing",
            )

            logging.info(
                "Marketing berhasil memublikasikan tugas %s: %s",
                task_id,
                message.jump_url,
            )

        except Exception as exc:
            try:
                from control_center_api import _record_diagnostic

                _record_diagnostic("error", "ai_marketing", "publikasi", "PUBLISH_FAILED",
                                   f"Marketing gagal mempublikasikan '{title}': {type(exc).__name__}: {exc}")
            except Exception:
                logging.exception("Kegagalan publikasi tidak bisa dicatat")
            logging.error(
                "Pemrosesan tugas Marketing gagal: task=%s error_type=%s",
                task_id, type(exc).__name__,
            )

            # Network timeout saat send tidak membuktikan pesan gagal terbit.
            # Kunci reservasi, minta keputusan Owner, dan jangan retry otomatis.
            if publication_reserved and message is None:
                try:
                    self.db.mark_marketing_publication_uncertain(
                        task_id, action_key or "unknown"
                    )
                    approval_id = self.settings.approval_channel_id
                    approval_channel = (
                        self.bot.get_channel(approval_id) if approval_id else None
                    )
                    if approval_channel is None and approval_id:
                        approval_channel = await self.bot.fetch_channel(approval_id)
                    if isinstance(approval_channel, discord.TextChannel):
                        await approval_channel.send(
                            "**INSIDEN PUBLIKASI AI MARKETING — PERLU KEPUTUSAN OWNER**\n"
                            f"Task: `{task_id}`\n"
                            f"Judul: {title[:180]}\n"
                            "Status Discord tidak dapat dipastikan. Tidak ada retry otomatis. "
                            "Periksa kanal publikasi, lalu gunakan salah satu perintah Owner:\n"
                            f"`marketingresolve {task_id} PUBLISHED` — jika sudah terbit\n"
                            f"`marketingresolve {task_id} RETRY` — jika dipastikan belum terbit.",
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                except Exception:
                    logging.exception(
                        "Gagal mencatat/mengirim insiden publikasi tidak pasti: %s",
                        task_id,
                    )

            try:
                self.db.finish_task(
                    task_id,
                    result=f"Gagal memublikasikan konten: {type(exc).__name__}",
                    success=False,
                    worker="Marketing",
                )
            except Exception:
                logging.exception(
                    "Gagal menyimpan status kegagalan tugas %s",
                    task_id,
                )

    @process_approved_tasks.before_loop
    async def before_process_approved_tasks(self):
        await self.bot.wait_until_ready()


    # ========================================================
    # COMMANDS
    # ========================================================

    @commands.group(
        name="market",
        invoke_without_command=True,
    )
    @commands.guild_only()
    async def market(self, ctx):
        await ctx.reply(
            "Perintah: `market audit` · `market destination` · `market status` · `market profile` · `market profile set <deskripsi>`",
            mention_author=False,
        )

    @market.command(name="audit")
    @commands.guild_only()
    async def market_audit(self, ctx):
        async with ctx.typing():
            report = await self.send_report(ctx.guild)

            chunks = split_discord_message(
                self.format_report(report),
                limit=1800,
            )

        total = len(chunks)

        header = (
            f"**LAPORAN MARKETING — BAGIAN 1/{total}**\n\n"
            if total > 1 else ""
        )

        await ctx.reply(
            header + chunks[0],
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

        for index, chunk in enumerate(
            chunks[1:],
            start=2,
        ):
            await ctx.send(
                f"**LAPORAN MARKETING — BAGIAN {index}/{total}**\n\n{chunk}",
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @market.group(name="profile", invoke_without_command=True)
    @commands.guild_only()
    async def market_profile(self, ctx):
        profile = self.get_community_profile(ctx.guild.id)
        await ctx.reply(
            f"**PROFIL KOMUNITAS**\n{profile}\n\n"
            "Owner dapat mengubahnya dengan `market profile set <deskripsi>`. ",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @market_profile.command(name="set")
    @commands.guild_only()
    async def market_profile_set(self, ctx, *, profile_text: str):
        if not self.is_owner(ctx.author.id):
            return await ctx.reply("Khusus Owner.", mention_author=False)
        try:
            self.set_community_profile(ctx.guild.id, profile_text, ctx.author.id)
        except ValueError as exc:
            return await ctx.reply(str(exc), mention_author=False)
        await ctx.reply(
            "Profil komunitas berhasil diperbarui. Audit Marketing berikutnya akan memakai profil ini.",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @market.command(name="destination")
    @commands.guild_only()
    async def market_destination(self, ctx):
        """Tampilkan kanal target dan izin efektif Bot Marketing tanpa mengubahnya."""
        channel_id = self.publish_channel_id
        if not channel_id:
            return await ctx.reply(
                "Kanal publikasi belum diatur. Tambahkan `MARKETING_PUBLISH_CHANNEL_ID=ID_KANAL_OBROLAN` di `.env`, lalu restart Bot Marketing.",
                mention_author=False,
            )

        channel = self.bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.NotFound:
                return await ctx.reply(
                    f"Kanal target `{channel_id}` tidak ditemukan. Periksa MARKETING_PUBLISH_CHANNEL_ID.",
                    mention_author=False,
                )
            except discord.Forbidden:
                return await ctx.reply(
                    "Bot Marketing tidak dapat melihat kanal target. Periksa View Channel.",
                    mention_author=False,
                )
            except discord.HTTPException as exc:
                return await ctx.reply(
                    f"Gagal memeriksa kanal target: {type(exc).__name__}.",
                    mention_author=False,
                )

        if not isinstance(channel, discord.TextChannel):
            return await ctx.reply(
                "Target harus berupa kanal teks biasa, bukan thread/forum.",
                mention_author=False,
            )

        bot_member = ctx.guild.get_member(self.bot.user.id)
        everyone = channel.permissions_for(ctx.guild.default_role)
        bot_permissions = (
            channel.permissions_for(bot_member) if bot_member else None
        )
        everyone_can_view = bool(getattr(everyone, "view_channel", False))
        everyone_can_send = bool(getattr(everyone, "send_messages", False))
        bot_can_view = bool(
            bot_permissions and getattr(bot_permissions, "view_channel", False)
        )
        bot_can_send = bool(
            bot_permissions and getattr(bot_permissions, "send_messages", False)
        )
        bot_can_send_polls = bool(
            bot_permissions and getattr(bot_permissions, "send_polls", False)
        )

        lines = [
            "**KONFIGURASI KANAL MARKETING**",
            f"Kanal: {getattr(channel, 'mention', f'`{channel.name}`')}",
            f"Channel ID: `{channel.id}`",
            f"Sumber konfigurasi: `{self.publish_channel_source}`",
            f"Bot Marketing — View Channel: **{'YA' if bot_can_view else 'TIDAK/TAK TERVERIFIKASI'}**",
            f"Bot Marketing — Send Messages: **{'YA' if bot_can_send else 'TIDAK/TAK TERVERIFIKASI'}**",
            f"Bot Marketing — Send Polls: **{'YA' if bot_can_send_polls else 'TIDAK/TAK TERVERIFIKASI'}**",
            f"@everyone — View Channel: **{'YA' if everyone_can_view else 'TIDAK'}**",
            f"@everyone — Send Messages: **{'YA' if everyone_can_send else 'TIDAK'}**",
        ]
        await ctx.reply(
            "\n".join(lines),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @market.command(name="status")
    @commands.guild_only()
    async def market_status(self, ctx):
        with self.connect() as con:
            events = con.execute(
                """
                SELECT COUNT(*) AS n
                FROM marketing_events
                WHERE guild_id = ?
                """,
                (str(ctx.guild.id),),
            ).fetchone()["n"]

            reports = con.execute(
                """
                SELECT COUNT(*) AS n
                FROM marketing_reports
                WHERE guild_id = ?
                """,
                (str(ctx.guild.id),),
            ).fetchone()["n"]

        await ctx.reply(
            f"Bot Marketing aktif. "
            f"Event metadata tersimpan: **{events}**; "
            f"laporan tersimpan: **{reports}**. "
            "Tidak menyimpan isi pesan.",
            mention_author=False,
        )

    # ========================================================
    # SCHEDULED AUDIT — SETIAP HARI 00.00 WIB
    # ========================================================

    @tasks.loop(
        time=datetime_time(
            hour=0,
            minute=0,
            tzinfo=ZoneInfo("Asia/Jakarta"),
        )
    )
    async def scheduled_audit(self):
        for guild in self.bot.guilds:
            try:
                await self.send_report(guild)

            except Exception:
                logging.exception(
                    "Audit berkala gagal untuk guild %s",
                    guild.id,
                )

    @scheduled_audit.before_loop
    async def before_scheduled_audit(self):
        await self.bot.wait_until_ready()

        logging.info(
            "Jadwal audit Marketing aktif: setiap hari pukul 00.00 WIB."
        )
    # ========================================================
    # OWNER TASK CONTROL
    # ========================================================

    def is_owner(self, user_id: int) -> bool:
        owner_id = (
            os.getenv("DISCORD_OWNER_ID")
            or os.getenv("MARKETING_OWNER_ID")
            or ""
        ).strip()

        return bool(owner_id) and str(user_id) == owner_id

    @commands.command(name="marketingstatus")
    async def marketing_status(
        self,
        ctx,
        task_id: str | None = None,
    ):
        if not self.is_owner(ctx.author.id):
            return await ctx.reply("Khusus Owner.")

        if task_id:
            task = self.db.get_task(task_id)
        else:
            with self.db.connect() as con:
                row = con.execute(
                    """
                    SELECT *
                    FROM tasks
                    WHERE worker = 'Marketing'
                    ORDER BY created_at DESC
                    LIMIT 1
                    """
                ).fetchone()

            task = dict(row) if row else None

        if not task:
            return await ctx.reply("Tugas Marketing tidak ditemukan.")

        result = task.get("result") or "Belum ada hasil."

        await ctx.reply(
            f"**STATUS MARKETING**\n"
            f"Task: `{task['task_id']}`\n"
            f"Judul: {task['title']}\n"
            f"Status: **{task['status']}**\n"
            f"Update: {task['updated_at']}\n"
            f"Hasil:\n```{result[:1000]}```",
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(name="marketingresolve")
    async def marketing_resolve(self, ctx, task_id: str, decision: str):
        if not self.is_owner(ctx.author.id):
            return await ctx.reply("Khusus Owner.")
        if not task_id.isalnum() or len(task_id) != 32:
            return await ctx.reply("Format Task ID tidak valid.")
        decision = decision.strip().upper()
        success, message = self.db.resolve_marketing_publication_incident(
            task_id, decision=decision, owner_id=str(ctx.author.id)
        )
        await ctx.reply(
            message,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(name="marketingretry")
    async def marketing_retry(self, ctx, task_id: str):
        if not self.is_owner(ctx.author.id):
            return await ctx.reply("Khusus Owner.")

        if not task_id.isalnum() or len(task_id) != 32:
            return await ctx.reply("Format Task ID tidak valid.")

        success, message = self.db.retry_failed_marketing_task(
            task_id,
            actor_id=str(ctx.author.id),
        )

        await ctx.reply(
            message,
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )


    # ========================================================
    # COG LIFECYCLE
    # ========================================================

    async def cog_load(self):
        self.scheduled_audit.start()
        self.process_approved_tasks.start()
        self.daily_post_loop.start()

    async def cog_unload(self):
        tasks_to_wait = []

        for loop in (self.scheduled_audit, self.process_approved_tasks, self.daily_post_loop):
            task = loop.get_task()
            if task is not None:
                loop.cancel()
                tasks_to_wait.append(task)

        if tasks_to_wait:
            await asyncio.gather(*tasks_to_wait, return_exceptions=True)


# ============================================================
# BOT FACTORY
# ============================================================

def create_marketing_bot():
    token = os.getenv(
        "MARKETING_DISCORD_BOT_TOKEN",
        "",
    ).strip()

    if not token:
        raise RuntimeError(
            "MARKETING_DISCORD_BOT_TOKEN belum diatur "
            "untuk Bot Marketing."
        )

    intents = discord.Intents.default()
    intents.message_content = True
    intents.members = True

    bot = MarketingBot(
        command_prefix="",
        intents=intents,
    )

    @bot.event
    async def on_ready():
        logging.info(
            "Bot Marketing online sebagai %s (ID: %s)",
            bot.user,
            bot.user.id if bot.user else "unknown",
        )

    @bot.event
    async def on_command_error(ctx, error):
        if isinstance(error, commands.CommandNotFound):
            return

        command_name = ctx.command.qualified_name if ctx.command else "unknown"
        logging.error(
            "[MARKETING COMMAND ERROR] Command=%s | ErrorType=%s",
            command_name,
            type(error).__name__,
        )

    return bot, token
