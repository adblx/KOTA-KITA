"""Pengaturan Pak Cupid dan gambar amplop surat."""
from __future__ import annotations

import io
import unicodedata

from PIL import Image, ImageDraw

from ai_workers.camat_welcome import _fit, compose

LETTER_SIZE = (1000, 700)
DESIGNS = {
    "design_private": ("Surat Private", "private", False),
    "design_private_opened": ("Surat Private Sudah Dibuka", "private", True),
    "design_public": ("Surat Public", "public", False),
    "design_public_opened": ("Surat Public Sudah Dibuka", "public", True),
}


def features() -> dict:
    enabled = ("enabled", "Aktif", "toggle", True)

    def feature(name, hint, *fields, media=""):
        return {"name": name, "hint": hint, "kind": "form", "media": bool(media), "media_hint": media,
                "preview": bool(media), "fields": list(fields)}

    result = {
        "surat": feature(
            "Surat", "Bot memasang pesan panel di channel surat sekitar 30 detik setelah disimpan.",
            enabled,
            ("channel", "Channel surat", "channel", ""),
            ("report_channel", "Channel laporan surat (khusus staf)", "channel", ""),
            ("title", "Judul panel", "text", "💌 SURAT WARGA"),
            ("text", "Isi panel", "multiline",
             "Tulis surat untuk warga lain. Pilih surat private atau public lewat tombol di bawah."),
            ("thread_title", "Judul thread ({nama} = penerima)", "text", "💌 Surat untuk {nama}")),
        "jodoh": feature(
            "Cari Jodoh (18+)",
            "Umur di bawah 18 tahun ditolak saat membuat profil.",
            enabled,
            ("channel", "Channel cari jodoh", "channel", ""),
            ("title", "Judul panel", "text", "💘 CARI JODOH (18+)"),
            ("text", "Isi panel", "multiline", "Buat profilmu lalu temukan teman kenalan."),
            ("thread_title", "Judul thread ({nama} = pemilik profil)", "text", "💘 Kenalan dengan {nama}")),
    }
    for kind, label in (("surat", "Surat"), ("jodoh", "Cari Jodoh")):
        for part, title in (("header", "Header"), ("footer", "Footer")):
            result[f"{kind}_{part}"] = {
                "name": f"{title} {label}", "kind": "form", "media": True, "preview": False,
                "hint": f"{title} pada pesan {label}. Aktifkan, isi tulisan, lalu simpan.",
                "media_hint": "Ikon kecil persegi (disarankan 128×128 px). Ikon hanya tampil bila ada tulisan.",
                "fields": [("enabled", "Aktif", "toggle", False), ("text", f"Tulisan {part}", "text", "KOTA KITA")]}
    for key, (name, _, _) in DESIGNS.items():
        result[key] = feature(
            "Desain " + name, "Upload amplop kosong. Nama penerima ditulis otomatis oleh bot.",
            media="Gambar/GIF 1000×700 px (ukuran lain dipotong otomatis), maksimal 4 MB.")
    return result


def _clean(name: str) -> str:
    """Font gambar tidak punya emoji; huruf hias diubah ke huruf biasa."""
    text = unicodedata.normalize("NFKC", name)
    return "".join(char for char in text if ord(char) < 0x2000).strip()[:32] or "Seseorang"


def _envelope(kind: str, opened: bool) -> bytes:
    """Amplop bawaan bila belum ada template yang di-upload."""
    main = (196, 22, 62) if kind == "private" else (45, 108, 190)
    width, height = LETTER_SIZE
    image = Image.new("RGB", LETTER_SIZE, tuple(value * 2 // 3 for value in main))
    draw = ImageDraw.Draw(image)
    box = (80, 90, width - 80, height - 70)
    draw.rectangle(box, fill=(255, 244, 238))
    tip = 20 if opened else 370
    draw.polygon([(box[0], box[1]), (box[2], box[1]), (width // 2, tip)], fill=main)
    draw.line([(box[0], box[3]), (width // 2, 370), (box[2], box[3])], fill=(236, 170, 160), width=4)
    if not opened:
        draw.ellipse((width // 2 - 55, 315, width // 2 + 55, 425), fill=(150, 15, 50))
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def render_letter(media: bytes | None, design: str, name: str) -> tuple[bytes, str]:
    _, kind, opened = DESIGNS[design]
    width, height = LETTER_SIZE
    layer = Image.new("RGBA", LETTER_SIZE)
    draw = ImageDraw.Draw(layer)
    note = "Sudah dibuka" if opened else (
        "Hanya penerima yang bisa membaca isinya" if kind == "private" else "Surat terbuka")
    for text, y, size in (("Untuk " + _clean(name), 0.76, 52), (note, 0.84, 26)):
        draw.text((width / 2, height * y), text, font=_fit(draw, text, width * 0.8, size),
                  anchor="mm", fill=(80, 10, 35), stroke_width=3, stroke_fill="white")
    return compose(media or _envelope(kind, opened), layer, gif_size=(600, 420))


def preview(feature: str, values: dict, media: bytes | None) -> tuple[str, bytes, str]:
    image, extension = render_letter(media, feature, "Nama Member")
    return "", image, extension
