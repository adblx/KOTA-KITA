"""Skema pengaturan Pak Camat dan perakitan gambar template."""
from __future__ import annotations

import asyncio
import io
import os
import time

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, ImageSequence

MAX_MEDIA_BYTES = 4 * 1024 * 1024
TEMPLATE_SIZE = (1024, 500)
KTP_SIZE = (1600, 900)
CARD_SIZE = (1200, 675)
_ROOT = os.path.dirname(os.path.dirname(__file__))
_FONT = os.path.join(_ROOT, "assets", "DejaVuSans-Bold.ttf")
_COMMAND_FIELDS = {
    "ktp": (("cmd_register", "buatktp"), ("cmd_show", "ktpku")),
    "rank": (("command", "rank"),),
    "leaderboard": (("command", "leaderboard"), ("command_short", "top")),
}
# Perintah lain yang sudah dipakai Pak Camat; tidak boleh dijadikan nama baru.
RESERVED_COMMANDS = {
    "afk", "saran", "brole", "ulangdm", "ulangannounce", "ulangsemua", "tescamat", "camatkirim",
    "addexp", "remexp", "setexp", "checkexp", "resetexp", "addchat", "remchat", "setchat",
    "addvoice", "remvoice", "setvoice", "boost",
}


def features() -> dict:
    """Fitur yang bisa diatur. Nilai default sama dengan perilaku bot."""
    enabled = ("enabled", "Aktif", "toggle", True)

    def feature(name, hint, *fields, media="", preview=False, kind="form", toggle=True):
        return {"name": name, "hint": hint, "kind": kind, "media": bool(media), "media_hint": media,
                "preview": preview, "fields": ([enabled] if toggle else []) + list(fields)}

    template = "Ukuran gambar/GIF 1024×500 px (ukuran lain dipotong otomatis), maksimal 4 MB."
    return {
        "welcome": feature(
            "Welcome Member", "Variabel: {nama} = member baru, {server} = nama server.",
            ("message", "Pesan sambutan", "multiline",
             "🎉 Selamat datang {nama} di **{server}**!\nSemoga betah dan ikut meramaikan komunitas kita.\n"
             "Silakan baca peraturan dan ambil role yang kamu inginkan."),
            media=template, preview=True),
        "goodbye": feature(
            "Goodbye Member", "Variabel: {nama} = member yang keluar, {server} = nama server.",
            ("message", "Pesan perpisahan", "multiline",
             "👋 {nama} telah meninggalkan **{server}**. Sampai jumpa lagi!"),
            media=template, preview=True),
        "dm": feature(
            "DM Panduan Member Baru", "Variabel: {nama}, {server}, {peraturan} dan {role} (link channel).",
            ("message", "Isi DM", "multiline",
             "Halo **{nama}**! 👋\n\nSelamat datang di **{server}**!\n\n"
             "Sebelum mulai beraktivitas, ikuti panduan berikut:\n\n"
             "📜 **1. Baca peraturan server**\n[Klik di sini]({peraturan})\n\n"
             "🎭 **2. Ambil role yang kamu inginkan**\n[Klik di sini]({role})\n\n"
             "🎥 **3. Apakah kamu seorang streamer?**\nPilih salah satu tombol di bawah ini.")),
        "roles": feature(
            "Role Otomatis", "Isi nama role persis seperti di Discord.",
            ("subs_role", "Role member baru", "text", os.getenv("CAMAT_SUBS_ROLE_NAME", "🧩 Subs")),
            ("creator_role", "Role streamer", "text", os.getenv("CAMAT_CREATOR_ROLE_NAME", "📷 Konten Kreator")),
            toggle=False),
        "levelup": feature(
            "Pengumuman Naik Level", "Variabel: {nama} = member, {jalur} = WARGA/VOICE.",
            ("message", "Pesan naik level", "multiline", "🎉 {nama} naik level **{jalur}**! Selamat, Warga Kota!"),
            media=template + " Tanpa template, bot mengirim kartu level biasa.", preview=True),
        "ktp": feature(
            "KTP Warga", "Nama perintah satu kata tanpa spasi.",
            ("cmd_register", "Perintah daftar KTP", "command", "buatktp"),
            ("cmd_show", "Perintah tampilkan KTP", "command", "ktpku"),
            media="Background KTP 1600×900 px, maksimal 4 MB.", preview=True),
        "rank": feature(
            "Rank (poin keaktifan)", "Nama perintah satu kata tanpa spasi.",
            ("command", "Perintah rank", "command", "rank"),
            media="Background rank 1200×675 px (gambar/GIF), maksimal 4 MB.", preview=True),
        "leaderboard": feature(
            "Leaderboard", "Nama perintah satu kata tanpa spasi.",
            ("command", "Perintah leaderboard", "command", "leaderboard"),
            ("command_short", "Perintah singkat", "command", "top"),
            media="Background leaderboard 1200×675 px (gambar/GIF), maksimal 4 MB. Tanpa background, bot mengirim teks.",
            preview=True),
        "role_creation": feature(
            "Buat Role", "Tulis satu nama role per baris. Izin yang dicentang berlaku untuk semuanya.",
            kind="role_batch", toggle=False),
        "embed": feature(
            "Kirim Pesan", "Pesan dikirim Pak Camat ke channel yang dipilih.",
            kind="embed_send", toggle=False),
        "edit_message": feature(
            "Edit Pesan", "Tempel link pesan yang pernah dikirim Pak Camat, lalu muat dan ubah isinya.",
            kind="embed_edit", toggle=False),
        "suggestion": feature(
            "Kritik & Saran", "Tanggal dan jam ditambahkan otomatis di belakang footer.",
            ("title", "Judul saran", "text", "💡 SARAN WARGA KOTA KITA"),
            ("footer", "Footer", "text", "KOTA KITA | Kotak Saran"),
            media="Ikon kecil footer: gambar persegi 128×128 px (Discord menampilkannya seukuran emoji).",
            preview=True),
        "afk": feature(
            "Pesan AFK", "Variabel: {nama} dan {alasan}.",
            ("set_message", "Saat member AFK", "multiline", "💤 {nama} sekarang AFK. Alasan: **{alasan}**"),
            ("back_message", "Saat kembali", "multiline", "👋 Selamat datang kembali, {nama}! Status AFK kamu sudah dihapus."),
            ("notice_message", "Saat member AFK di-mention", "multiline", "💤 **{nama}** sedang AFK: {alasan}")),
        "ghost_ping": feature(
            "Deteksi Ghost Ping", "Variabel: {pengirim}, {target}, {channel}.",
            ("message", "Pesan peringatan", "multiline",
             "👻 **Ghost ping terdeteksi**\n**Pengirim:** {pengirim}\n**Target:** {target}\n**Channel:** {channel}")),
    }


async def setting(feature: str) -> dict:
    from control_center_api import get_feature
    values, _ = await asyncio.to_thread(get_feature, "pak_camat", feature)
    return values


async def setting_with_media(feature: str):
    from control_center_api import get_feature
    return await asyncio.to_thread(get_feature, "pak_camat", feature)


_aliases: tuple[float, dict] = (0.0, {})


async def resolve_command(command: str) -> str | None:
    """Ubah nama perintah kustom ke nama asli. None berarti nama lama yang sudah diganti."""
    global _aliases
    expires, table = _aliases
    if time.monotonic() >= expires:
        table, defaults = {}, set()
        for feature, fields in _COMMAND_FIELDS.items():
            values = await setting(feature)
            for key, original in fields:
                defaults.add(original)
                table[str(values[key]).lower()] = original
        for original in defaults:
            table.setdefault(original, None)
        _aliases = (time.monotonic() + 10, table)
    return table.get(command, command)


def command_names() -> dict:
    return {f"{feature}.{key}": original for feature, fields in _COMMAND_FIELDS.items() for key, original in fields}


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
    if kind not in {"PNG", "JPEG", "GIF", "WEBP", "MPO"}:
        raise ValueError("Format harus PNG, JPG, WEBP, atau GIF.")
    return "image/" + kind.lower()


def font(size: int):
    try:
        return ImageFont.truetype(_FONT, size)
    except OSError:
        return ImageFont.load_default(size)


def _fit(draw, text, max_width, size):
    while size > 12 and draw.textlength(text, font=font(size)) > max_width:
        size -= 2
    return font(size)


def compose(media: bytes, overlay: Image.Image, gif_size=None, max_frames=24) -> tuple[bytes, str]:
    """Tempel overlay di atas background (gambar/GIF) seukuran overlay."""
    source = Image.open(io.BytesIO(media))
    animated = getattr(source, "is_animated", False)
    size = gif_size if animated and gif_size else overlay.size
    layer = overlay if size == overlay.size else overlay.resize(size, Image.Resampling.LANCZOS)

    def frame_of(frame):
        canvas = ImageOps.fit(frame.convert("RGBA"), size)
        canvas.alpha_composite(layer)
        return canvas.convert("RGB")

    output = io.BytesIO()
    if not animated:
        frame_of(source).save(output, "PNG")
        return output.getvalue(), "png"
    step = max(1, -(-source.n_frames // max_frames))
    frames, durations = [], []
    for index, frame in enumerate(ImageSequence.Iterator(source)):
        duration = frame.info.get("duration", 100) or 100
        if index % step == 0:
            frames.append(frame_of(frame))
            durations.append(duration)
        else:
            durations[-1] += duration
        if index > 300:
            break
    frames[0].save(output, "GIF", save_all=True, append_images=frames[1:], duration=durations, loop=0)
    if output.tell() > 8 * 1024 * 1024 and max_frames > 6:
        return compose(media, overlay, gif_size, max_frames // 2)
    return output.getvalue(), "gif"


NEON = (0xC9, 0x93, 0xBE)


def neon_font(size: int):
    try:
        face = ImageFont.truetype(os.path.join(_ROOT, "assets", "BigShouldersDisplay.ttf"), size)
        face.set_variation_by_axes([900])
        return face
    except OSError:
        return font(size)


def neon_layer(size: tuple[int, int], text: str) -> Image.Image:
    """Tulisan neon di tengah: pendar #c993be, inti terang, dan bayangan agar terbaca."""
    width, height = size
    text = text.strip()
    probe = ImageDraw.Draw(Image.new("L", (1, 1)))
    points = max(14, int(min(height * 0.42, width * 0.2)))
    while True:
        face = neon_font(points)
        box = probe.multiline_textbbox((0, 0), text, font=face, anchor="mm", align="center", spacing=points // 8)
        if points <= 14 or (box[2] - box[0] <= width * 0.84 and box[3] - box[1] <= height * 0.72):
            break
        points -= 2

    def mask(stroke):
        image = Image.new("L", size)
        ImageDraw.Draw(image).multiline_text(
            (width / 2, height / 2), text, font=face, fill=255, anchor="mm", align="center",
            spacing=points // 8, stroke_width=stroke, stroke_fill=255)
        return image

    layer = Image.new("RGBA", size)

    def paint(color, alpha, radius, strength):
        soft = alpha.filter(ImageFilter.GaussianBlur(radius)).point(lambda v: min(255, int(v * strength)))
        tint = Image.new("RGBA", size, color + (0,))
        tint.putalpha(soft)
        layer.alpha_composite(tint)

    unit = max(1.0, points / 48)
    letters = mask(0)
    tube = mask(max(1, round(unit * 0.8)))
    inner = letters  # inti selebar huruf supaya tetap terlihat tebal
    paint((14, 2, 20), mask(round(unit * 3)), unit * 8, 0.75)  # bayangan lembut untuk gambar terang
    paint((190, 55, 165), tube, unit * 7, 1.5)    # pendar luar, magenta lebih pekat
    paint(NEON, tube, unit * 2.8, 1.5)            # pendar utama
    paint(NEON, tube, unit * 0.9, 1.4)
    paint(NEON, tube, 0.5, 1.0)                   # badan huruf berwarna #c993be
    paint((238, 204, 231), inner, unit * 0.15, 1.0)  # inti tabung neon
    return layer


def square_icon(media: bytes) -> bytes:
    with Image.open(io.BytesIO(media)) as source:
        icon = ImageOps.fit(source.convert("RGBA"), (128, 128))
    output = io.BytesIO()
    icon.save(output, "PNG")
    return output.getvalue()


def render_neon(media: bytes, text: str) -> tuple[bytes, str]:
    """Gambar/GIF dengan tulisan neon di tengah, rasio asli dipertahankan."""
    with Image.open(io.BytesIO(media)) as source:
        width, height = source.size
        animated = getattr(source, "is_animated", False)
    scale = min(1.0, (800 if animated else 1600) / max(width, height))
    size = (max(1, int(width * scale)), max(1, int(height * scale)))
    return compose(media, neon_layer(size, text))


def render(media: bytes, avatar: bytes | None, name: str, headline: str = "WELCOME") -> tuple[bytes, str]:
    """Template 1024x500: foto profil, judul, lalu nama member."""
    width, height = TEMPLATE_SIZE
    layer = Image.new("RGBA", TEMPLATE_SIZE)
    draw = ImageDraw.Draw(layer)
    diameter = int(height * 0.44)
    left, top = (width - diameter) // 2, int(height * 0.09)
    if avatar:
        face = ImageOps.fit(Image.open(io.BytesIO(avatar)).convert("RGBA"), (diameter, diameter))
    else:
        face = Image.new("RGBA", (diameter, diameter), (100, 110, 160, 255))
    mask = Image.new("L", (diameter, diameter))
    ImageDraw.Draw(mask).ellipse((0, 0, diameter - 1, diameter - 1), fill=255)
    layer.paste(face, (left, top), mask)
    draw.ellipse((left, top, left + diameter, top + diameter), outline="white", width=5)
    for text, y, size in ((headline, 0.69, 74), (name[:40], 0.85, 44)):
        draw.text((width / 2, height * y), text, font=_fit(draw, text, width * 0.9, size),
                  anchor="mm", fill="white", stroke_width=4, stroke_fill="black")
    return compose(media, layer)


def render_leaderboard(media: bytes, title: str, rows: list[tuple[str, int, int, int]]) -> tuple[bytes, str]:
    """rows: (nama, total_poin, level_chat, level_voice), maksimal 10."""
    width, height = CARD_SIZE
    layer = Image.new("RGBA", CARD_SIZE, (0, 0, 0, 60))
    draw = ImageDraw.Draw(layer, "RGBA")
    heading = "".join(c for c in title if c.isalnum() or c in " &-|.!").strip() or "LEADERBOARD"
    draw.text((width / 2, 52), heading, font=_fit(draw, heading, width - 80, 46), anchor="mm", fill="white")
    for index, (name, total, chat, voice) in enumerate(rows[:10]):
        y = 100 + index * 56
        color = [(255, 211, 135), (210, 225, 240), (225, 165, 120)][index] if index < 3 else (255, 255, 255)
        draw.rounded_rectangle((40, y, width - 40, y + 48), radius=14, fill=(10, 20, 45, 190))
        draw.text((66, y + 24), f"#{index + 1}", font=font(26), anchor="lm", fill=color)
        draw.text((150, y + 24), name[:28], font=_fit(draw, name[:28], 520, 26), anchor="lm", fill=color)
        draw.text((width - 64, y + 24), f"{total:,} poin  •  CHAT Lv.{chat}  •  VOICE Lv.{voice}",
                  font=font(20), anchor="rm", fill="white")
    return compose(media, layer, gif_size=(800, 450))


def render_suggestion(title: str, footer: str, icon: bytes | None) -> tuple[bytes, str]:
    """Tiruan embed saran Discord untuk preview."""
    image = Image.new("RGB", (900, 420), (49, 51, 56))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((24, 24, 876, 396), radius=10, fill=(43, 45, 49))
    draw.rectangle((24, 24, 32, 396), fill=(241, 196, 15))
    title = "".join(c for c in title if ord(c) < 0x2000).strip()  # font tidak punya emoji
    draw.text((56, 52), title, font=_fit(draw, title, 790, 34), fill="white")
    draw.text((56, 124), "Contoh saran dari warga Kota Kita.", font=font(26), fill=(219, 222, 225))
    draw.text((56, 200), "Pengirim", font=font(25), fill="white")
    draw.text((56, 240), "Anonim", font=font(25), fill=(219, 222, 225))
    x = 56
    if icon:
        small = ImageOps.fit(Image.open(io.BytesIO(icon)).convert("RGBA"), (34, 34))
        mask = Image.new("L", (34, 34))
        ImageDraw.Draw(mask).ellipse((0, 0, 33, 33), fill=255)
        mask = Image.composite(small.getchannel("A"), Image.new("L", (34, 34)), mask)
        image.paste(small, (x, 326), mask)
        x += 46
    text = f"{footer} • 26/12/2026 13:00"
    draw.text((x, 343), text, font=_fit(draw, text, 840 - x, 22), anchor="lm", fill=(181, 186, 193))
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue(), "png"


def preview(feature: str, values: dict, media: bytes | None) -> tuple[str, bytes | None, str]:
    """(teks pesan, gambar, ekstensi) seperti yang akan dikirim bot."""
    import types

    name = "Nama Member"
    if feature in ("welcome", "goodbye", "levelup"):
        template = values["message"]
        if "{nama}" not in template:
            template += " {nama}"
        text = fill(template, nama="@" + name, server="KOTA KITA", jalur="WARGA")
        headline = {"welcome": "WELCOME", "goodbye": "GOODBYE", "levelup": "LEVEL UP"}[feature]
        if not media:
            return text, None, ""
        image, extension = render(media, None, name, headline)
        return text, image, extension
    if feature == "suggestion":
        image, extension = render_suggestion(values["title"], values["footer"], media)
        return "", image, extension

    from ai_workers.rank import calculate_level, get_rank_info, render_level_card
    member = types.SimpleNamespace(id=123456789012345678, display_name=name, name="member", mention="@" + name,
                                   joined_at=None, created_at=None, roles=[], guild=None, top_role=None)
    if feature == "ktp":
        from ai_workers.ktp import generate_ktp
        text = f"Ketik {values['cmd_register']} untuk daftar, {values['cmd_show']} untuk menampilkan KTP."
        args = dict(member=member, chat_points=1200, voice_points=800, avatar_bytes=None, badge_bytes=None,
                    calculate_level=calculate_level, rank_name=get_rank_info(calculate_level(2000)[0])[0])
        if not media:
            return text, generate_ktp(**args).getvalue(), "png"
        image, extension = compose(media, generate_ktp(**args, overlay=True))
        return text, image, extension
    if feature == "rank":
        text = f"Ketik {values['command']} untuk melihat kartu ini."
        if not media:
            return text, render_level_card(member, 1200, 800).getvalue(), "png"
        image, extension = compose(media, render_level_card(member, 1200, 800, overlay=True), gif_size=(800, 450))
        return text, image, extension
    text = f"Perintah: {values['command']} / {values['command_short']}"
    if not media:
        return text + "\nTanpa background, leaderboard dikirim sebagai teks.", None, ""
    rows = [(f"Member {i}", 5000 - i * 350, 8 - i // 2, 6 - i // 3) for i in range(1, 11)]
    image, extension = render_leaderboard(media, "LEADERBOARD LEVEL WARGA", rows)
    return text, image, extension
