"""Rute aplikasi: Kirim Pesan lewat Marketing dan postingan harian sekarang."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from datetime import datetime
from types import SimpleNamespace

from flask import jsonify, request

from . import daily_post
from .app_approvals import draft_key
from .config import Settings
from .database import Database
from .inference import InferenceClient


def _polish(text: str) -> str:
    from bot.marketing import MarketingBot

    writer = SimpleNamespace(ai=InferenceClient(role="marketing"), publish_channel_id=0)
    return asyncio.run(MarketingBot.generate_marketing_content(
        writer, "Pesan dari Owner", f"Tulis ulang dengan rapi tanpa menambah isi:\n{text}",
        expected_channel_id=0, deliverable_type="TEXT_PUBLICATION"))


def register(app, require_roles, db_factory, json_error):
    def info():
        with db_factory() as con:
            channels = [dict(r) for r in con.execute("SELECT id,name,category FROM cc_channels ORDER BY position")]
        db = Database(Settings.from_env().database_path)
        with db.connect() as con:
            sent = [dict(r) for r in con.execute(
                "SELECT title,status,result,created_at FROM tasks WHERE title LIKE 'Pesan dari aplikasi%' "
                "ORDER BY created_at DESC LIMIT 5")]
        for item in sent:
            item["result"] = str(item["result"] or "")[:600]
        return channels, sent

    @app.get("/api/v1/manager/send")
    @require_roles("Owner")
    def manager_send_info():
        channels, sent = info()
        return jsonify({"ok": True, "channels": channels, "sent": sent})

    @app.post("/api/v1/manager/preview")
    @require_roles("Owner")
    def manager_preview():
        text = str((request.get_json(silent=True) or {}).get("text", "")).strip()
        if not 5 <= len(text) <= 1800:
            return json_error("Isi pesan 5 sampai 1800 karakter.", 400)
        try:
            return jsonify({"ok": True, "text": _polish(text)})
        except Exception as exc:
            logging.exception("Marketing gagal merapikan pesan")
            return json_error(f"AI Marketing gagal merapikan pesan: {exc}"[:1500], 502)

    @app.post("/api/v1/manager/send")
    @require_roles("Owner")
    def manager_send():
        body = request.get_json(silent=True) or {}
        text = str(body.get("text", "")).strip()
        channel_id = str(body.get("channel_id", ""))
        if not 1 <= len(text) <= 1900:
            return json_error("Isi pesan 1 sampai 1900 karakter.", 400)
        with db_factory() as con:
            channel = con.execute("SELECT id,name FROM cc_channels WHERE id=?", (channel_id,)).fetchone()
            guild = con.execute("SELECT value FROM cc_meta WHERE key='guild_id'").fetchone()
        if not channel:
            return json_error("Pilih channel tujuan.", 400)
        if not guild:
            return json_error("Data server belum diterima dari Pak Camat. Tunggu sekitar 1 menit.", 409)
        settings = Settings.from_env()
        db = Database(settings.database_path)
        title = f"Pesan dari aplikasi [{uuid.uuid4().hex[:8]}]"
        description = (
            "PUBLISH_COMMUNITY_CONTENT\n"
            "DIRECT_OWNER_INSTRUCTION\n"
            f"DIRECT_OWNER_CHANNEL_ID={channel['id']}\n"
            f"DIRECT_OWNER_GUILD_ID={guild['value']}\n"
            f"DIRECT_OWNER_DISCORD_ID={settings.owner_id}\n\n"
            f"TARGET KANAL: #{channel['name']}\n"
            f"TEKS DARI OWNER:\n{re.sub(r'(?m)^(DIRECT_OWNER_|DELIVERABLE_TYPE=)', '- ', text)}"
        ).strip()
        # Isi disimpan dulu supaya yang terbit persis seperti yang ditulis Owner.
        from control_center_api import save_draft

        save_draft(draft_key(title, description), text)
        db.create_direct_task(title=title, description=description, requested_by=str(settings.owner_id))
        return jsonify({"ok": True, "message": "Dikirim ke antrean Marketing, terbit dalam sekitar 15 detik."})

    @app.post("/api/v1/marketing/daily")
    @require_roles("Owner")
    def marketing_daily_now():
        try:
            message = asyncio.run(daily_post.create_post(daily_post.settings_values(), datetime.now(daily_post.WITA)))
        except Exception as exc:
            logging.exception("Postingan harian manual gagal")
            return json_error(f"Gagal membuat postingan: {exc}"[:1500], 502)
        return jsonify({"ok": True, "message": message})
