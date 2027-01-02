"""Pengaturan AI Marketing dan AI Manager yang diatur dari aplikasi."""
from __future__ import annotations

import os
import re


def marketing_features() -> dict:
    return {"harian": {
        "name": "Postingan Harian", "kind": "form", "media": False, "media_hint": "", "preview": False,
        "hint": "Satu postingan tiap hari dari hari nasional atau berita terbaru. Jika terbit otomatis "
                "dimatikan, postingan menunggu di Approval.",
        "fields": [
            ("enabled", "Aktif", "toggle", True),
            ("auto", "Terbitkan otomatis tanpa approval", "toggle", False),
            ("time", "Jam dibuat (WITA), contoh 09:00", "text", "09:00"),
            ("channel", "Channel publikasi Marketing", "channel", ""),
            ("topics", "Topik berita (satu per baris)", "multiline",
             "Mobile Legends update\nFree Fire update\nRoblox update"),
            ("days", "Hari khusus tambahan (tanggal-bulan nama, satu per baris)", "multiline",
             "17-08 Hari Kemerdekaan Republik Indonesia"),
            ("style", "Gaya tulisan", "multiline", "Santai, ramah, singkat, dengan sedikit emoji."),
        ]}}


def manager_features() -> dict:
    return {"kirim": {
        "name": "Kirim Pesan lewat Marketing", "kind": "manager_send", "media": False, "media_hint": "",
        "preview": False, "hint": "Tulis pesan, lalu AI Marketing mengirimnya ke channel pilihan.",
        "fields": []}}


def check_values(values: dict) -> None:
    if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", values.get("time", "").strip()):
        raise ValueError("Jam harus berformat 00:00 sampai 23:59.")


def publish_channel_id() -> int | None:
    """Channel dari aplikasi; kalau kosong, memakai MARKETING_PUBLISH_CHANNEL_ID."""
    try:
        from control_center_api import get_feature

        chosen = get_feature("ai_marketing", "harian")[0].get("channel", "")
    except Exception:
        chosen = ""
    chosen = str(chosen or os.getenv("MARKETING_PUBLISH_CHANNEL_ID", "")).strip()
    return int(chosen) if chosen.isdigit() else None
