"""Skema pengaturan Pak Camat dan perakitan gambar sambutan."""
from __future__ import annotations

import asyncio
import io
import os

from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageSequence

MAX_MEDIA_BYTES = 4 * 1024 * 1024
_FONT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "assets", "DejaVuSans-Bold.ttf")


def features() -> dict:
    """Fitur yang bisa diatur. Nilai default sama dengan perilaku lama."""
    def feature(name, hint, *fields):
        return {"name": name, "media": False, "hint": hint,
                "fields": [("enabled", "Aktif", "toggle", True), *fields]}

    return {
        "afk": feature(
            "Pesan AFK", "Variabel: {nama} dan {alasan}.",
            ("set_message", "Saat member AFK", "multiline", "💤 {nama} sekarang AFK. Alasan: **{alasan}**"),
            ("back_message", "Saat kembali", "multiline", "👋 Selamat datang kembali, {nama}! Status AFK kamu sudah dihapus."),
            ("notice_message", "Saat member AFK di-mention", "multiline", "💤 **{nama}** sedang AFK: {alasan}"),
        ),
        "ghost_ping": feature(
            "Deteksi Ghost Ping", "Variabel: {pengirim}, {target}, {channel}.",
            ("message", "Pesan peringatan", "multiline",
             "👻 **Ghost ping terdeteksi**\n**Pengirim:** {pengirim}\n**Target:** {target}\n**Channel:** {channel}"),
        ),
        "ktp": feature(
            "KTP Warga", "Variabel: {nama} = member.",
            ("message", "Pesan pendaftaran (buatktp)", "multiline",
             "🪪 **PENDAFTARAN KTP WARGA KOTA KITA**\nPilih gender untuk melanjutkan pendaftaran."),
            ("caption", "Teks kartu (ktpku)", "text", "🪪 **KTP Warga Kota Kita — {nama}**"),
        ),
        "rank": feature(
            "Rank & Leaderboard", "Mengatur perintah rank, leaderboard, dan top.",
            ("title", "Judul leaderboard", "text", "🏆 **LEADERBOARD LEVEL WARGA**"),
        ),
        "role_creation": feature(
            "Buat Role (brole)", "Variabel: {role} = nama role. Persetujuan Owner tetap wajib.",
            ("message", "Pesan sebelum formulir", "multiline", "Sebutkan tujuan role melalui formulir berikut:"),
        ),
        "suggestion": feature(
            "Kritik & Saran", "Judul yang tampil di atas setiap saran.",
            ("title", "Judul saran", "text", "💡 SARAN WARGA KOTA KITA"),
        ),
        "welcome": {
            "name": "Welcome Member", "media": True,
            "hint": "Variabel: {nama} = member baru, {server} = nama server.",
            "fields": [
                ("enabled", "Aktif", "toggle", True),
                ("message", "Pesan sambutan", "multiline",
                 "🎉 Selamat datang {nama} di **{server}**!\n"
                 "Semoga betah dan ikut meramaikan komunitas kita.\n"
                 "Silakan baca peraturan dan ambil role yang kamu inginkan."),
            ],
        },
        "dm": {
            "name": "DM Panduan Member Baru", "media": False,
            "hint": "Variabel: {nama}, {server}, {peraturan} dan {role} (link channel).",
            "fields": [
                ("enabled", "Aktif", "toggle", True),
                ("message", "Isi DM", "multiline",
                 "Halo **{nama}**! 👋\n\nSelamat datang di **{server}**!\n\n"
                 "Sebelum mulai beraktivitas, ikuti panduan berikut:\n\n"
                 "📜 **1. Baca peraturan server**\n[Klik di sini]({peraturan})\n\n"
                 "🎭 **2. Ambil role yang kamu inginkan**\n[Klik di sini]({role})\n\n"
                 "🎥 **3. Apakah kamu seorang streamer?**\nPilih salah satu tombol di bawah ini."),
            ],
        },
        "roles": {
            "name": "Role Otomatis", "media": False,
            "hint": "Isi nama role persis seperti di Discord.",
            "fields": [
                ("subs_role", "Role member baru", "text", os.getenv("CAMAT_SUBS_ROLE_NAME", "🧩 Subs")),
                ("creator_role", "Role streamer", "text", os.getenv("CAMAT_CREATOR_ROLE_NAME", "📷 Konten Kreator")),
            ],
        },
        "levelup": {
            "name": "Pengumuman Naik Level", "media": False,
            "hint": "Variabel: {nama} = member, {jalur} = WARGA/VOICE.",
            "fields": [
                ("enabled", "Aktif", "toggle", True),
                ("message", "Pesan naik level", "multiline", "🎉 {nama} naik level **{jalur}**! Selamat, Warga Kota!"),
            ],
        },
    }


async def setting(feature: str) -> dict:
    from control_center_api import get_feature
    values, _ = await asyncio.to_thread(get_feature, "pak_camat", feature)
    return values


def fill(template: str, **values: str) -> str:
    for key, value in values.items():
        template = template.replace("{" + key + "}", value)
    return template[:2000]


def check_media(data: bytes) -> str:
    """Kembalikan mime gambar yang valid, atau raise ValueError."""
    if not data or len(data) > MAX_MEDIA_BYTES:
        raise ValueError("Ukuran gambar/GIF maksimal 4 MB.")
    try:
        with Image.open(io.BytesIO(data)) as image:
            kind, (width, height) = image.format, image.size
            if width * height > 16_000_000:
                raise ValueError("Resolusi gambar terlalu besar.")
            image.verify()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("File bukan gambar/GIF yang valid.") from exc
    if kind not in {"PNG", "JPEG", "GIF", "WEBP"}:
        raise ValueError("Format harus PNG, JPG, WEBP, atau GIF.")
    return "image/" + kind.lower()


def _font(draw, text, max_width, size):
    while size > 12:
        font = ImageFont.truetype(_FONT, size)
        if draw.textlength(text, font=font) <= max_width:
            break
        size -= 2
    return ImageFont.truetype(_FONT, size)


def _overlay(size, avatar: bytes | None, name: str) -> Image.Image:
    """Lapisan transparan: foto profil, tulisan WELCOME, lalu nama."""
    width, height = size
    layer = Image.new("RGBA", size)
    draw = ImageDraw.Draw(layer)
    diameter = int(height * 0.44)
    left, top = (width - diameter) // 2, int(height * 0.10)
    if avatar:
        face = ImageOps.fit(Image.open(io.BytesIO(avatar)).convert("RGBA"), (diameter, diameter))
    else:
        face = Image.new("RGBA", (diameter, diameter), (100, 110, 160, 255))
    mask = Image.new("L", (diameter, diameter))
    ImageDraw.Draw(mask).ellipse((0, 0, diameter - 1, diameter - 1), fill=255)
    layer.paste(face, (left, top), mask)
    draw.ellipse((left, top, left + diameter, top + diameter), outline="white", width=max(2, height // 110))
    for text, y, scale in (("WELCOME", 0.69, 0.15), (name, 0.85, 0.09)):
        font = _font(draw, text, width * 0.9, int(height * scale))
        draw.text((width / 2, height * y), text, font=font, anchor="mm", fill="white",
                  stroke_width=max(2, height // 120), stroke_fill="black")
    return layer


def render(media: bytes, avatar: bytes | None, name: str) -> tuple[bytes, str]:
    """Gabungkan template dengan profil member. Kembalikan (bytes, ekstensi)."""
    source = Image.open(io.BytesIO(media))
    animated = getattr(source, "is_animated", False)
    size = (480, 270) if animated else (800, 450)
    layer = _overlay(size, avatar, name[:40])

    def compose(frame):
        canvas = ImageOps.fit(frame.convert("RGBA"), size)
        canvas.alpha_composite(layer)
        return canvas.convert("RGB")

    output = io.BytesIO()
    if not animated:
        compose(source).save(output, "PNG")
        return output.getvalue(), "png"
    step = max(1, -(-source.n_frames // 40))  # maksimal 40 frame
    frames, durations = [], []
    for index, frame in enumerate(ImageSequence.Iterator(source)):
        duration = frame.info.get("duration", 100) or 100
        if index % step == 0:
            frames.append(compose(frame))
            durations.append(duration)
        else:
            durations[-1] += duration
    frames[0].save(output, "GIF", save_all=True, append_images=frames[1:], duration=durations, loop=0)
    return output.getvalue(), "gif"
