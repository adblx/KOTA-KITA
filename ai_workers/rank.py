from __future__ import annotations

import asyncio
import re

import aiohttp
import io
import logging
import os
import random
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

import discord
from PIL import Image, ImageDraw, ImageFont, ImageOps


# ==================================================
# KONFIGURASI SISTEM RANK
# ==================================================

BASE_DIR = Path(__file__).resolve().parent.parent
_exp_db_raw = Path(os.getenv("CAMAT_EXP_DB_PATH", "data/camat_exp.sqlite3"))
EXP_DB = _exp_db_raw if _exp_db_raw.is_absolute() else BASE_DIR / _exp_db_raw
EXP_DB.parent.mkdir(parents=True, exist_ok=True)

CHAT_EXP_MIN = 5
CHAT_EXP_MAX = 15
CHAT_EXP_COOLDOWN = 60
VOICE_POINT_AMOUNT = 5
VOICE_POINT_INTERVAL = 300

CARD_WIDTH = 1200
CARD_HEIGHT = 675
RANK_FONT_REGULAR = BASE_DIR / "assets" / "DejaVuSans.ttf"
RANK_FONT_BOLD = BASE_DIR / "assets" / "DejaVuSans-Bold.ttf"

exp_cooldowns: dict[tuple[int, int], float] = {}

# Urutan badge mengikuti urutan rank yang sudah dikonfirmasi Owner.
# Setiap rank berlaku untuk 10 level; perhitungan EXP tidak diubah.
RANKS = [
    ("Pendatang", "<:pendatang:1570214604519243786>"),
    ("Warga", "<:warga:1570214634110197930>"),
    ("Ketua RT", "<:ketuaRT:1570214893091819540>"),
    ("Ketua RW", "<:ketuaRW:1570214969893589102>"),
    ("Anggota Karang Taruna", "<:anggotakarangtaruna:1570215059752222750>"),
    ("Anggota Ormas", "<:anggotaormas:1570215136474566707>"),
    ("Ketua Ormas", "<:ketuaormas:1570215211468591104>"),
    ("Kepala Lingkungan", "<:kepalalingkungan:1570215288652308512>"),
    ("Lurah", "<:lurah:1570215374048337993>"),
    ("Camat", "<:camat:1570215438380572743>"),
    ("Sekretaris Kecamatan", "<:sekretariskecamatan:1570215507368615966>"),
    ("Kepala Dinas", "<:kepaladinas:1570215598292733982>"),
    ("Asisten Wali Kota", "<:asistenwalikota:1570215696049373376>"),
    ("Kepala Bagian", "<:kepalabagian:1570215769516806315>"),
    ("Staf Ahli Wali Kota", "<:stafahliwalikota:1570215840987615343>"),
    ("Pejabat Senior", "<:pejabatsenior:1570216009418277026>"),
    ("Wakil Wali Kota", "<:wakilwalikota:1570216104218067085>"),
    ("Wakil Wali Kota Muda", "<:wakilwalikotamuda:1570216190511415508>"),
    ("Wakil Wali Kota Madya", "<:wakilwalikotamadya:1570216270387740732>"),
    ("Wakil Wali Kota Utama", "<:wakilwalikotautama:1570216365300916354>"),
]


@contextmanager
def get_exp_connection():
    conn = sqlite3.connect(EXP_DB, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            yield conn
    finally:
        if os.name == "posix":
            for suffix in ("", "-wal", "-shm"):
                path = Path(str(EXP_DB) + suffix)
                if path.exists():
                    os.chmod(path, 0o600)
        conn.close()


def init_exp_database():
    with get_exp_connection() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        # Tabel lama dipertahankan untuk migrasi dan kompatibilitas.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS member_exp (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                exp INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS exp_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                owner_id INTEGER NOT NULL,
                target_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                amount INTEGER NOT NULL,
                old_exp INTEGER NOT NULL,
                new_exp INTEGER NOT NULL,
                reason TEXT,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS exp_boost (
                guild_id INTEGER PRIMARY KEY,
                multiplier INTEGER NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                created_by INTEGER NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS member_points (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                chat_points INTEGER NOT NULL DEFAULT 0,
                voice_points INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS voice_award_state (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                last_award_at REAL NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            )
        """)

        # Migrasi aman: EXP lama menjadi CHAT points satu kali.
        old_rows = conn.execute(
            "SELECT guild_id, user_id, exp FROM member_exp"
        ).fetchall()
        for row in old_rows:
            conn.execute("""
                INSERT OR IGNORE INTO member_points
                    (guild_id, user_id, chat_points, voice_points)
                VALUES (?, ?, ?, 0)
            """, (row["guild_id"], row["user_id"], max(0, row["exp"])))

    logging.info("Database Level Warga CHAT/VOICE siap.")


def get_member_points(guild_id, user_id):
    with get_exp_connection() as conn:
        row = conn.execute("""
            SELECT chat_points, voice_points
            FROM member_points WHERE guild_id=? AND user_id=?
        """, (guild_id, user_id)).fetchone()
    if row is None:
        return 0, 0
    return int(row["chat_points"]), int(row["voice_points"])


def set_member_points(guild_id, user_id, chat_points=None, voice_points=None):
    chat_value = (
        None if chat_points is None
        else max(0, int(chat_points))
    )
    voice_value = (
        None if voice_points is None
        else max(0, int(voice_points))
    )

    with get_exp_connection() as conn:
        conn.execute("""
            INSERT INTO member_points (
                guild_id, user_id, chat_points, voice_points
            )
            VALUES (?, ?, COALESCE(?, 0), COALESCE(?, 0))
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                chat_points = COALESCE(
                    excluded.chat_points,
                    member_points.chat_points
                ),
                voice_points = COALESCE(
                    excluded.voice_points,
                    member_points.voice_points
                )
        """, (
            guild_id,
            user_id,
            chat_value,
            voice_value,
        ))

        row = conn.execute("""
            SELECT chat_points, voice_points
            FROM member_points
            WHERE guild_id = ? AND user_id = ?
        """, (guild_id, user_id)).fetchone()

    return int(row["chat_points"]), int(row["voice_points"])

def add_member_points(guild_id, user_id, track, amount):
    amount = int(amount)
    if amount < 0:
        raise ValueError("Point amount cannot be negative.")
    if track not in {"chat", "voice"}:
        raise ValueError("Track must be 'chat' or 'voice'.")
    column = "chat_points" if track == "chat" else "voice_points"
    with get_exp_connection() as conn:
        conn.execute(
            f"""
            INSERT INTO member_points (guild_id, user_id, {column})
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET
                {column} = member_points.{column} + excluded.{column}
            """,
            (guild_id, user_id, amount),
        )
        row = conn.execute(
            """
            SELECT chat_points, voice_points
            FROM member_points
            WHERE guild_id = ? AND user_id = ?
            """,
            (guild_id, user_id),
        ).fetchone()
    return int(row["chat_points"]), int(row["voice_points"])


def get_member_exp(guild_id, user_id):
    return get_member_points(guild_id, user_id)[0]


def change_member_exp(guild_id, user_id, new_exp):
    return set_member_points(guild_id, user_id, chat_points=max(0, int(new_exp)))[0]


def record_exp_audit(guild_id, owner_id, target_id, action, amount,
                     old_exp, new_exp, reason=""):
    with get_exp_connection() as conn:
        conn.execute("""
            INSERT INTO exp_audit (
                guild_id, owner_id, target_id, action, amount,
                old_exp, new_exp, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (guild_id, owner_id, target_id, action, amount,
              old_exp, new_exp, reason, datetime.now(timezone.utc).isoformat()))


def calculate_level(total_exp):
    total_exp = max(0, int(total_exp))
    level = 0
    while total_exp >= (100 * (level + 1) * (level + 2) // 2):
        level += 1
    current_level_start = 100 * level * (level + 1) // 2
    next_level_total = 100 * (level + 1) * (level + 2) // 2
    return level, current_level_start, next_level_total


def get_rank_info(level):
    level = max(0, int(level))
    if level <= 0:
        return "Calon Pendatang", RANKS[0][1]
    if level > 200:
        stars = min(5, ((level - 201) // 50) + 1)
        return f"Wakil Wali Kota Utama {'★' * stars}", RANKS[-1][1]
    index = min(19, (level - 1) // 10)
    return RANKS[index]


def get_rank(level):
    return get_rank_info(level)[0]


def get_rank_emoji(level):
    return get_rank_info(level)[1]



async def fetch_rank_badge(level, guild=None):
    """Ambil badge dari cache guild; jika gagal, coba Discord CDN."""
    markup = get_rank_emoji(level)
    match = re.search(r":(\d+)>$", markup)

    if not match:
        logging.error("Format emoji badge tidak valid: %s", markup)
        return None

    emoji_id = int(match.group(1))

    # Percobaan pertama: ambil dari cache emoji guild.
    if guild is not None:
        emoji = discord.utils.get(guild.emojis, id=emoji_id)

        if emoji is not None:
            try:
                return await emoji.url.read()
            except Exception:
                logging.exception(
                    "Gagal membaca emoji dari cache guild: %s. Mencoba CDN.",
                    emoji_id
                )

        else:
            logging.warning(
                "Emoji %s tidak ditemukan di cache guild %s. Mencoba CDN.",
                emoji_id,
                guild.id
            )

    # Percobaan kedua: ambil langsung dari Discord CDN.
    url = f"https://cdn.discordapp.com/emojis/{emoji_id}.png?size=128&quality=lossless"

    try:
        timeout = aiohttp.ClientTimeout(total=15)

        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                if response.status != 200:
                    logging.error(
                        "CDN badge gagal: HTTP %s | Emoji ID: %s",
                        response.status,
                        emoji_id
                    )
                    return None

                image_bytes = await response.read()

                if not image_bytes:
                    logging.error("CDN mengembalikan gambar kosong: %s", emoji_id)
                    return None

                return image_bytes

    except Exception:
        logging.exception(
            "Gagal mengambil badge dari Discord CDN: %s",
            emoji_id
        )
        return None



def _rank_font(size, bold=False):
    candidates = [
        RANK_FONT_BOLD if bold else RANK_FONT_REGULAR,
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
             else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold
             else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf"),
    ]
    for path in candidates:
        try:
            if path.exists():
                return ImageFont.truetype(str(path), size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _fit_font(draw, text, max_width, start_size, min_size=14, bold=True):
    for size in range(start_size, min_size - 1, -2):
        font = _rank_font(size, bold)
        if draw.textbbox((0, 0), str(text), font=font)[2] <= max_width:
            return font
    return _rank_font(min_size, bold)


def _rounded_avatar(image, size):
    avatar = ImageOps.fit(
        image.convert("RGB"), (size, size), centering=(0.5, 0.42)
    ).convert("RGBA")
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    avatar.putalpha(mask)
    return avatar


def render_level_card(member, chat_points, voice_points, avatar_bytes=None,
                       badge_bytes=None, announcement_track=None, overlay=False):
    """Render kartu rank Kota Kita bergaya glass; perhitungan rank tetap utuh."""
    # ==================================================
    # PENGATURAN VISUAL KARTU (ubah nilai di bagian ini)
    # Opacity memakai rentang 0-255. Background akhir tetap
    # opaque/RGB agar aman dipakai sebagai gambar kartu Discord.
    # ==================================================
    MAIN_BACKGROUND_OPACITY = 25
    GLASS_PANEL_OPACITY = 174

    # Opacity ornamen background (0-100%)
    BACKGROUND_ORNAMENT_OPACITY = 50

    # Ornamen badge rank di tengah background
    CENTER_BADGE_ENABLED = True
    CENTER_BADGE_SIZE = 600
    CENTER_BADGE_POSITION_X = 600
    CENTER_BADGE_POSITION_Y = 330
    CENTER_BADGE_OPACITY = 12  # 0-100%

    BADGE_WIDTH = 112
    BADGE_HEIGHT = 112
    BADGE_POSITION_X = 950
    BADGE_POSITION_Y = 145

    RANK_LABEL_FONT_SIZE = 25
    RANK_LABEL_MIN_FONT_SIZE = 16
    RANK_LABEL_COLOR = (241, 248, 255, 255)
    RANK_LABEL_SPACING = 8
    RANK_LABEL_MAX_WIDTH = 210
    RANK_LABEL_LETTER_SPACING = 1

    # Pengaturan tulisan rank berikutnya
    NEXT_RANK_FONT_SIZE = 16
    NEXT_RANK_COLOR = (87, 205, 239, 255)
    NEXT_RANK_SPACING = 5
    NEXT_RANK_MAX_WIDTH = 300
    NEXT_RANK_POSITION_X = 1005
    NEXT_RANK_POSITION_Y = 295
    
    # Pengaturan posisi TITLE utama
    TITLE_POSITION_X = 600
    TITLE_POSITION_Y = 25

    chat_points = max(0, int(chat_points))
    voice_points = max(0, int(voice_points))
    total = chat_points + voice_points
    total_level, _, _ = calculate_level(total)
    rank_name, _ = get_rank_info(total_level)

    W, H = CARD_WIDTH, CARD_HEIGHT
    navy = (8, 19, 37, 255)
    white = (241, 248, 255, 255)
    muted = (155, 183, 207, 255)
    cyan = (87, 205, 239, 255)
    pale = (180, 226, 247, 255)
    gold = (255, 211, 135, 255)

    # Opacity background mengatur lapisan warna utama di atas warna dasar.
    base = Image.new("RGBA", (W, H), (3, 10, 22, 255))
    background_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    background_layer.paste((8, 19, 37, max(0, min(255, int(MAIN_BACKGROUND_OPACITY)))),
                           (0, 0, W, H))
    base.alpha_composite(background_layer)
    draw = ImageDraw.Draw(base, "RGBA")



    # Ornamen geometris dengan opacity independen.
    ornament_opacity = max(
        0,
        min(100, int(BACKGROUND_ORNAMENT_OPACITY))
    )

    ornament_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ornament_draw = ImageDraw.Draw(ornament_layer, "RGBA")

    # Persentase opacity dikonversi menjadi alpha 0-255.
    def ornament_alpha(strength=1.0):
        return int(255 * (ornament_opacity / 100) * strength)

    # Garis geometris
    for i in range(8):
        x = 55 + i * 160
        ornament_draw.line(
            (x, 0, x + 270, H),
            fill=(61, 134, 184, ornament_alpha(0.35)),
            width=2
        )

    # Lingkaran geometris
    for cx, cy, radius in [
        (1070, 115, 95),
        (160, 555, 120),
        (610, 330, 170)
    ]:
        ornament_draw.ellipse(
            (cx-radius, cy-radius, cx+radius, cy+radius),
            outline=(86, 184, 222, ornament_alpha(0.40)),
            width=2
        )

    # Ornamen sudut
    ornament_draw.polygon(
        [(0, 500), (220, 675), (0, 675)],
        fill=(36, 111, 160, ornament_alpha(0.30))
    )

    ornament_draw.polygon(
        [(1200, 0), (1040, 0), (1200, 160)],
        fill=(36, 111, 160, ornament_alpha(0.30))
    )

    # Terapkan ornamen ke background.
    base.alpha_composite(ornament_layer)

    # ==================================================
    # ORNAMEN BADGE RANK DI TENGAH BACKGROUND
    # ==================================================
    if CENTER_BADGE_ENABLED and badge_bytes:
        try:
            center_badge = Image.open(
                io.BytesIO(badge_bytes)
            ).convert("RGBA")

            center_size = max(1, int(CENTER_BADGE_SIZE))

            # Paksa ukuran badge mengikuti konfigurasi.
            original_width, original_height = center_badge.size

            scale = center_size / max(original_width, original_height)

            new_width = max(1, int(original_width * scale))
            new_height = max(1, int(original_height * scale))

            center_badge = center_badge.resize(
                (new_width, new_height),
                Image.Resampling.LANCZOS
            )

            # Atur opacity secara independen.
            opacity = max(
                0,
                min(100, int(CENTER_BADGE_OPACITY))
            )

            alpha = center_badge.getchannel("A")
            alpha = alpha.point(
                lambda value: int(value * opacity / 100)
            )
            center_badge.putalpha(alpha)

            # Posisikan berdasarkan titik tengah.
            center_x = int(CENTER_BADGE_POSITION_X)
            center_y = int(CENTER_BADGE_POSITION_Y)

            center_badge_x = center_x - center_badge.width // 2
            center_badge_y = center_y - center_badge.height // 2

            base.alpha_composite(
                center_badge,
                (center_badge_x, center_badge_y)
            )

        except Exception:
            logging.exception(
                "Gagal merender ornamen badge tengah."
            )

    if overlay:  # latar dari Pengaturan: buang latar bawaan
        base = Image.new("RGBA", (W, H), (3, 10, 22, 60))
        draw = d = ImageDraw.Draw(base, "RGBA")

    panel_alpha = max(0, min(255, int(GLASS_PANEL_OPACITY)))

    def glass(box, radius=24, fill=(17, 39, 65, 174)):
        """Panel glass dengan opacity terpusat pada satu pengaturan."""
        overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay, "RGBA")
        panel_fill = (fill[0], fill[1], fill[2], panel_alpha)
        od.rounded_rectangle(box, radius=radius, fill=panel_fill,
                             outline=(112, 198, 229, min(130, panel_alpha)), width=2)
        x1, y1, x2, _ = box
        od.line((x1 + radius, y1 + 2, x2 - radius, y1 + 2),
                fill=(220, 246, 255, min(115, panel_alpha)), width=2)
        base.alpha_composite(overlay)

    def text_center(text, xy, font, color, anchor="mm"):
        ImageDraw.Draw(base, "RGBA").text(xy, text, font=font, fill=color, anchor=anchor)

    # Header berada di luar panel profil.
    text_center(
        "KOTA KITA",
        (TITLE_POSITION_X, TITLE_POSITION_Y),
        _rank_font(68, True),
        (112, 195, 238, 255),
        "mt"
    )
    subtitle = (f"LEVEL {announcement_track.upper()} MENINGKAT!"
                if announcement_track else "PROFIL LEVEL WARGA")
    text_center(subtitle, (W // 2, 91), _rank_font(22, True), muted, "mt")

    # Panel profil ringkas.
    glass((36, 126, 1164, 326), radius=26)
    avatar_size, avatar_x, avatar_y = 142, 66, 157
    d = ImageDraw.Draw(base, "RGBA")
    d.ellipse((avatar_x-5, avatar_y-5, avatar_x+avatar_size+5, avatar_y+avatar_size+5),
              fill=(31, 105, 151, 255), outline=cyan, width=2)
    try:
        if not avatar_bytes:
            raise ValueError("avatar kosong")
        avatar = Image.open(io.BytesIO(avatar_bytes))
        base.alpha_composite(_rounded_avatar(avatar, avatar_size), (avatar_x, avatar_y))
    except Exception:
        d.ellipse((avatar_x, avatar_y, avatar_x+avatar_size, avatar_y+avatar_size),
                  fill=(35, 70, 100, 255))
        d.text((avatar_x+avatar_size//2, avatar_y+avatar_size//2), "?",
               font=_rank_font(56, True), fill=white, anchor="mm")

    display_name = getattr(member, "display_name", None) or getattr(member, "name", "Warga")
    username = getattr(member, "name", display_name)
    d.text((242, 164), "WARGA", font=_rank_font(14, True), fill=muted)
    d.text((242, 190), display_name,
           font=_fit_font(d, display_name, 500, 38, 21, True), fill=white)
    d.text((244, 237), f"@{username}", font=_rank_font(18), fill=muted)
    level_line = f"LEVEL {total_level}  •  {rank_name.upper()}"
    d.text((242, 273), level_line,
           font=_fit_font(d, level_line, 520, 21, 15, True), fill=gold)

    # Badge berdiri tanpa kotak; alpha asli PNG dan rasio aspek dipertahankan.
    badge_x = int(BADGE_POSITION_X)
    badge_y = int(BADGE_POSITION_Y)
    badge_w = max(1, int(BADGE_WIDTH))
    badge_h = max(1, int(BADGE_HEIGHT))
    try:
        if badge_bytes:
            badge = Image.open(io.BytesIO(badge_bytes)).convert("RGBA")
            badge.thumbnail((badge_w, badge_h), Image.Resampling.LANCZOS)
            badge_x_center = badge_x + badge_w // 2
            badge_y_center = badge_y + badge_h // 2
            base.alpha_composite(
                badge,
                (badge_x_center - badge.width // 2,
                 badge_y_center - badge.height // 2)
            )
        else:
            # Fallback sederhana juga tanpa panel/kotak.
            fallback_size = min(badge_w, badge_h, 82)
            fallback = Image.new("RGBA", (fallback_size, fallback_size), (0, 0, 0, 0))
            fd = ImageDraw.Draw(fallback, "RGBA")
            fd.ellipse((2, 2, fallback_size-3, fallback_size-3),
                       fill=(35, 112, 158, 220), outline=cyan, width=2)
            fd.text((fallback_size//2, fallback_size//2), "★",
                    font=_rank_font(max(20, int(fallback_size * 0.58)), True),
                    fill=gold, anchor="mm")
            base.alpha_composite(
                fallback,
                (badge_x + (badge_w-fallback_size)//2,
                 badge_y + (badge_h-fallback_size)//2)
            )
    except Exception:
        logging.exception("Gagal merender gambar badge rank.")

    # ==================================================
    # LABEL RANK SAAT INI
    # ==================================================

    badge_center_x = badge_x + badge_w // 2
    label_y = badge_y + badge_h + int(RANK_LABEL_SPACING)

    badge_label = rank_name.upper()

    # Cari ukuran font yang sesuai dengan batas lebar.
    label_font = _rank_font(
        int(RANK_LABEL_FONT_SIZE),
        True
    )

    while label_font.size > RANK_LABEL_MIN_FONT_SIZE:
        text_width = d.textbbox(
            (0, 0),
            badge_label,
            font=label_font
        )[2]

        if text_width <= RANK_LABEL_MAX_WIDTH:
            break

        label_font = _rank_font(label_font.size - 1, True)

    # Gambar seluruh tulisan sekaligus agar spasi dan kerning alami.
    d.text(
        (badge_center_x, label_y),
        badge_label,
        font=label_font,
        fill=RANK_LABEL_COLOR,
        anchor="mt"
    )

    # Menentukan rank berikutnya berdasarkan urutan 20 rank.
    if total_level <= 0:
        next_rank_name = RANKS[0][0]
    elif total_level > 200:
        next_rank_name = "MAX RANK"
    else:
        current_rank_index = min(19, (total_level - 1) // 10)

        if current_rank_index < 19:
            next_rank_name = RANKS[current_rank_index + 1][0]
        else:
            next_rank_name = "MAX RANK"

    # Tulisan BERIKUTNYA
    label_bbox = d.textbbox((0, 0), badge_label, font=label_font)
    label_height = label_bbox[3] - label_bbox[1]

    next_rank_text = f"BERIKUTNYA: {next_rank_name.upper()}"

    next_rank_font = _fit_font(
        d,
        next_rank_text,
        max(30, int(NEXT_RANK_MAX_WIDTH)),
        max(8, int(NEXT_RANK_FONT_SIZE)),
        8,
        True
    )

    d.text(
        (NEXT_RANK_POSITION_X, NEXT_RANK_POSITION_Y),
        next_rank_text,
        font=next_rank_font,
        fill=NEXT_RANK_COLOR,
        anchor="mt"
    )


    # Tiga panel statistik terpisah.
    stat_cards = [
        (36, 346, 394, 438, "CHAT", chat_points, cyan),
        (421, 346, 779, 438, "VOICE", voice_points, pale),
        (806, 346, 1164, 438, "TOTAL POIN", total, gold),
    ]
    for x1, y1, x2, y2, label, value, accent in stat_cards:
        glass((x1, y1, x2, y2), radius=18)
        d = ImageDraw.Draw(base, "RGBA")
        d.text((x1+22, y1+15), label, font=_rank_font(13, True), fill=muted)
        d.text((x1+22, y1+40), f"{value:,}", font=_rank_font(27, True), fill=accent)

    # Dua panel progress CHAT dan VOICE.
    def draw_track_progress(box, label, points, accent):
        x1, y1, x2, y2 = box
        glass(box, radius=20)
        level, level_start, next_total = calculate_level(points)
        span = max(1, next_total - level_start)
        earned = min(span, max(0, points - level_start))
        percent = min(1.0, earned / span)
        remaining = max(0, next_total - points)
        d = ImageDraw.Draw(base, "RGBA")
        d.text((x1+22, y1+17), f"PROGRESS {label}",
               font=_rank_font(14, True), fill=white)
        d.text((x2-22, y1+17), f"{percent*100:.1f}%",
               font=_rank_font(14, True), fill=accent, anchor="ra")
        bar = (x1+22, y1+48, x2-22, y1+61)
        d.rounded_rectangle(bar, radius=7, fill=(37, 59, 81, 255))
        fill_width = int((bar[2]-bar[0]) * percent)
        if fill_width:
            d.rounded_rectangle((bar[0], bar[1], bar[0]+fill_width, bar[3]),
                                radius=7, fill=accent)
        d.text((x1+22, y1+72), f"Level {level}",
               font=_rank_font(13, True), fill=pale)
        d.text((x2-22, y1+72), f"Kurang {remaining:,} poin",
               font=_rank_font(13), fill=muted, anchor="ra")

    draw_track_progress((36, 458, 590, 572), "CHAT", chat_points, cyan)
    draw_track_progress((610, 458, 1164, 572), "VOICE", voice_points, pale)

    # Footer glass terpisah dari seluruh konten utama.
    glass((180, 594, 1020, 645), radius=16)
    text_center("KOTA KITA • GUNAKAN RANK UNTUK MELIHAT PROFIL WARGA",
                (W//2, 620), _rank_font(12, True), muted)

    if overlay:
        return base
    output = io.BytesIO()
    base.convert("RGB").save(output, format="PNG", optimize=True)
    output.seek(0)
    return output



async def create_level_card(member, chat_points, voice_points, avatar_bytes=None,
                            announcement_track=None):
    total_level = calculate_level(chat_points + voice_points)[0]
    badge_bytes = await fetch_rank_badge(total_level, getattr(member, "guild", None))
    return await asyncio.to_thread(
        render_level_card, member, chat_points, voice_points,
        avatar_bytes, badge_bytes, announcement_track
    )


def get_active_boost(guild_id):
    now = datetime.now(timezone.utc)
    with get_exp_connection() as conn:
        row = conn.execute(
            "SELECT * FROM exp_boost WHERE guild_id = ?", (guild_id,)
        ).fetchone()
    if row is None:
        return None
    end_time = datetime.fromisoformat(row["end_time"])
    if now >= end_time:
        with get_exp_connection() as conn:
            conn.execute("DELETE FROM exp_boost WHERE guild_id = ?", (guild_id,))
        return None
    return row


def start_exp_boost(guild_id, multiplier, duration_minutes, owner_id):
    now = datetime.now(timezone.utc)
    end_time = now + timedelta(minutes=duration_minutes)
    with get_exp_connection() as conn:
        conn.execute("""
            INSERT INTO exp_boost (
                guild_id, multiplier, start_time, end_time, created_by
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                multiplier=excluded.multiplier,
                start_time=excluded.start_time,
                end_time=excluded.end_time,
                created_by=excluded.created_by
        """, (guild_id, multiplier, now.isoformat(), end_time.isoformat(), owner_id))
    return end_time


def stop_exp_boost(guild_id):
    with get_exp_connection() as conn:
        conn.execute("DELETE FROM exp_boost WHERE guild_id = ?", (guild_id,))


def update_voice_timestamp(guild_id, user_id, timestamp=None):
    import time
    timestamp = time.time() if timestamp is None else timestamp
    with get_exp_connection() as conn:
        conn.execute("""
            INSERT INTO voice_award_state (guild_id, user_id, last_award_at)
            VALUES (?, ?, ?)
            ON CONFLICT(guild_id, user_id) DO UPDATE SET last_award_at=excluded.last_award_at
        """, (guild_id, user_id, timestamp))


def remove_voice_timestamp(guild_id, user_id):
    with get_exp_connection() as conn:
        conn.execute(
            "DELETE FROM voice_award_state WHERE guild_id=? AND user_id=?",
            (guild_id, user_id)
        )



async def award_chat_exp(message, announce_level_up):
    if message.guild is None or message.author.bot:
        return

    content = message.content.strip()
    if len(content) < 5:
        return

    first_word = content.split()[0].lower()
    blocked_commands = {
        "addexp", "remexp", "setexp", "checkexp", "resetexp",
        "addchat", "remchat", "setchat", "addvoice", "remvoice", "setvoice",
        "rank", "leaderboard", "top", "boost", "tescamat", "ktpku",
        "ulangdm", "ulangannounce", "ulangsemua", "brole"
    }

    if first_word in blocked_commands:
        return

    key = (message.guild.id, message.author.id)
    now = asyncio.get_running_loop().time()
    previous = exp_cooldowns.get(key, 0)

    if now - previous < CHAT_EXP_COOLDOWN:
        return

    amount = random.randint(CHAT_EXP_MIN, CHAT_EXP_MAX)
    boost = get_active_boost(message.guild.id)

    if boost:
        amount *= boost["multiplier"]

    chat_before, voice_before = get_member_points(
        message.guild.id,
        message.author.id
    )

    old_total_level = calculate_level(
        chat_before + voice_before
    )[0]

    chat_after = chat_before + amount

    set_member_points(
        message.guild.id,
        message.author.id,
        chat_points=chat_after
    )

    exp_cooldowns[key] = now

    new_total_level = calculate_level(
        chat_after + voice_before
    )[0]

    if new_total_level > old_total_level:
        await announce_level_up(message.author, "warga")

async def handle_owner_exp(message, command, parts, owner_id):
    if message.author.id != owner_id:
        await message.reply("⛔ Perintah ini khusus Owner server.")
        return
    if not message.mentions:
        await message.reply("Format: `addexp @member 500` (mengelola CHAT).")
        return
    target = message.mentions[0]
    if target.bot:
        await message.reply("Poin untuk akun bot tidak didukung.")
        return

    guild_id, target_id = message.guild.id, target.id
    chat, voice = get_member_points(guild_id, target_id)
    track = "voice" if "voice" in command else "chat"
    current = voice if track == "voice" else chat

    if command == "checkexp":
        cl, _, cn = calculate_level(chat)
        vl, _, vn = calculate_level(voice)
        await message.reply(
            f"👤 **{target.display_name}**\n"
            f"💬 CHAT: **{chat:,}** poin • Level **{cl}** ({get_rank(cl)}) • berikutnya {max(0, cn-chat):,}\n"
            f"🎙️ VOICE: **{voice:,}** poin • Level **{vl}** ({get_rank(vl)}) • berikutnya {max(0, vn-voice):,}\n"
            f"✨ TOTAL: **{chat+voice:,}** poin"
        )
        return

    if command == "resetexp":
        if len(parts) < 3 or parts[2].upper() != "KONFIRMASI":
            await message.reply(f"Konfirmasi dengan: `resetexp {target.mention} KONFIRMASI`")
            return
        set_member_points(guild_id, target_id, 0, 0)
        record_exp_audit(guild_id, message.author.id, target_id, "RESET_BOTH", chat+voice, chat+voice, 0, "Owner reset CHAT dan VOICE")
        await message.reply(f"✅ Poin CHAT dan VOICE {target.mention} berhasil direset.")
        return

    if len(parts) < 3:
        await message.reply(f"Format: `{command} @member JUMLAH`")
        return
    try:
        amount = int(parts[2])
    except ValueError:
        await message.reply("Jumlah poin harus berupa angka.")
        return
    if amount <= 0:
        await message.reply("Jumlah poin harus lebih dari 0.")
        return

    if command in ("addexp", "addchat", "addvoice"):
        new_value, action = current + amount, "ADD"
    elif command in ("remexp", "remchat", "remvoice"):
        new_value, action = max(0, current - amount), "REMOVE"
    elif command in ("setexp", "setchat", "setvoice"):
        new_value, action = amount, "SET"
    else:
        return

    if track == "voice":
        set_member_points(guild_id, target_id, voice_points=new_value)
    else:
        set_member_points(guild_id, target_id, chat_points=new_value)
    record_exp_audit(
        guild_id, message.author.id, target_id, f"{action}_{track.upper()}",
        amount, current, new_value, "Owner point management"
    )
    level = calculate_level(new_value)[0]
    await message.reply(
        f"✅ Poin **{track.upper()}** {target.mention} diperbarui.\n"
        f"Sebelumnya: **{current:,}** • Sekarang: **{new_value:,}**\n"
        f"Level: **{level}** • Rank: **{get_rank(level)}**"
    )


async def handle_boost(message, parts, owner_id):
    if message.author.id != owner_id:
        await message.reply("⛔ Pengaturan EXP Boost hanya untuk Owner.")
        return
    if len(parts) < 2:
        await message.reply("Format:\n`boost start 2 60`\n`boost stop`\n`boost status`")
        return

    action = parts[1].lower()
    guild_id = message.guild.id
    if action == "start":
        if len(parts) < 4:
            await message.reply("Format: `boost start 2 60`")
            return
        try:
            multiplier, duration = int(parts[2]), int(parts[3])
        except ValueError:
            await message.reply("Pengali dan durasi harus berupa angka.")
            return
        if multiplier not in (2, 3, 5):
            await message.reply("Pengali yang tersedia: 2, 3, atau 5.")
            return
        if not 1 <= duration <= 10080:
            await message.reply("Durasi harus antara 1 sampai 10.080 menit.")
            return
        end_time = start_exp_boost(guild_id, multiplier, duration, message.author.id)
        await message.reply(
            f"🎉 **EXP BOOST DIMULAI!**\nPengali: **{multiplier}×**\n"
            f"Durasi: **{duration} menit**\nBerakhir: <t:{int(end_time.timestamp())}:F>"
        )
    elif action == "stop":
        stop_exp_boost(guild_id)
        await message.reply("🛑 EXP Boost telah dihentikan.")
    elif action == "status":
        boost = get_active_boost(guild_id)
        if boost is None:
            await message.reply("ℹ️ Tidak ada EXP Boost aktif.")
            return
        end_time = datetime.fromisoformat(boost["end_time"])
        await message.reply(
            f"🎉 **EXP BOOST AKTIF**\nPengali: **{boost['multiplier']}×**\n"
            f"Berakhir: <t:{int(end_time.timestamp())}:R>"
        )
    else:
        await message.reply("Pilihan: `start`, `stop`, atau `status`.")


async def handle_rank(message):
    target = message.mentions[0] if message.mentions else message.author
    if target.bot:
        await message.reply("Bot tidak memiliki data Level Warga.")
        return
    chat_points, voice_points = get_member_points(message.guild.id, target.id)
    from ai_workers.camat_welcome import compose, setting_with_media
    try:
        avatar_bytes = await target.display_avatar.with_size(256).read()
        _, background = await setting_with_media("rank")
        extension = "png"
        if background:
            total_level = calculate_level(chat_points + voice_points)[0]
            badge = await fetch_rank_badge(total_level, message.guild)
            foreground = await asyncio.to_thread(
                render_level_card, target, chat_points, voice_points, avatar_bytes, badge, None, True)
            image, extension = await asyncio.to_thread(compose, background, foreground, (800, 450))
            card = io.BytesIO(image)
        else:
            card = await create_level_card(target, chat_points, voice_points, avatar_bytes)
    except Exception:
        logging.exception("Gagal membuat kartu level untuk member %s", target.id)
        await message.reply(
            "Gagal membuat kartu Level Warga. Pastikan Pillow sudah terpasang.",
            mention_author=False
        )
        return
    await message.reply(
        file=discord.File(card, filename=f"level-warga-{target.id}.{extension}"),
        mention_author=False
    )


async def handle_leaderboard(message):
    from ai_workers.camat_welcome import render_leaderboard, setting_with_media
    _, background = await setting_with_media("leaderboard")
    title = "🏆 **LEADERBOARD LEVEL WARGA**"
    with get_exp_connection() as conn:
        rows = conn.execute("""
            SELECT user_id, chat_points, voice_points,
                   (chat_points + voice_points) AS total_points
            FROM member_points WHERE guild_id=?
            ORDER BY total_points DESC, user_id ASC LIMIT 10
        """, (message.guild.id,)).fetchall()
    if not rows:
        await message.reply("Belum ada data poin warga.")
        return
    if background:
        entries = []
        for row in rows:
            member = message.guild.get_member(row["user_id"])
            entries.append((member.display_name if member else f"Member {row['user_id']}", row["total_points"],
                            calculate_level(row["chat_points"])[0], calculate_level(row["voice_points"])[0]))
        try:
            image, extension = await asyncio.to_thread(render_leaderboard, background, title, entries)
            await message.reply(file=discord.File(io.BytesIO(image), filename=f"leaderboard.{extension}"))
            return
        except Exception:
            logging.exception("Gagal membuat gambar leaderboard; mengirim teks.")
    lines = [title, ""]
    medals = ["🥇", "🥈", "🥉"]
    for index, row in enumerate(rows):
        member = message.guild.get_member(row["user_id"])
        name = member.display_name if member else f"Member {row['user_id']}"
        chat_level = calculate_level(row["chat_points"])[0]
        voice_level = calculate_level(row["voice_points"])[0]
        medal = medals[index] if index < 3 else f"`{index+1}.`"
        lines.append(
            f"{medal} **{name}** — **{row['total_points']:,} poin** "
            f"(CHAT Lv.{chat_level} • VOICE Lv.{voice_level})"
        )
    await message.reply("\n".join(lines))
