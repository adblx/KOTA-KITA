"""Approval AI di aplikasi: daftar, preview, dan keputusan Owner."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from types import SimpleNamespace

from flask import g, jsonify, request

from .config import Settings
from .database import Database, build_handoff
from .marketing_settings import publish_channel_id

CHOICES = {"marketing": "OWNER_SELECTED_MARKETING", "manager": "OWNER_SELECTED_MANAGER"}
ROLE_WORKER = "Discord Role Creation"
_db_factory = None  # diisi register()


def _tables(con):
    con.execute("""CREATE TABLE IF NOT EXISTS cc_drafts (
        key TEXT PRIMARY KEY, content TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    con.execute("""CREATE TABLE IF NOT EXISTS cc_rejections (
        approval_id TEXT PRIMARY KEY, reason TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")


def draft_key(title: str, description: str) -> str:
    return hashlib.sha256(f"{title}\n{description}".encode()).hexdigest()


def find_draft(title: str, description: str):
    """Isi yang sudah dilihat Owner di preview, supaya yang terbit sama persis."""
    if _db_factory is None:
        return None
    with _db_factory() as con:
        _tables(con)
        row = con.execute("SELECT content FROM cc_drafts WHERE key=?", (draft_key(title, description),)).fetchone()
    return json.loads(row["content"]) if row else None


def take_rejections() -> list[tuple[str, str]]:
    """Penolakan dari aplikasi yang belum dibuatkan alternatif oleh AI Manager."""
    if _db_factory is None:
        return []
    with _db_factory() as con:
        _tables(con)
        rows = con.execute("SELECT approval_id,reason FROM cc_rejections ORDER BY created_at").fetchall()
        con.execute("DELETE FROM cc_rejections")
    return [(row["approval_id"], row["reason"]) for row in rows]


def _store():
    settings = Settings.from_env()
    return settings, Database(settings.database_path)


def _section(text: str, name: str) -> str:
    match = re.search(rf"<<<{name}_START>>>\s*(.*?)\s*<<<{name}_END>>>", text, re.S)
    return match.group(1) if match else ""


def _readable(text: str) -> str:
    text = text.replace("PUBLISH_COMMUNITY_CONTENT\n", "")
    text = re.sub(r"<<<[A-Z_]+>>>\n?", "", text)
    return re.sub(
        r"DELIVERABLE_TYPE=(\w+)",
        lambda m: "Format: " + ("Polling Discord" if m.group(1) == "NATIVE_POLL" else "Pesan teks"),
        text,
    ).strip()


def _options(row) -> list[dict]:
    """Pilihan persetujuan, sama dengan tombol yang ada di Discord."""
    description = str(row["description"])
    if (row["worker"] == "AI Manager Proposal" and "<<<MARKETING_ORIGINAL_START>>>" in description
            and "Tidak ada usulan spesifik Marketing yang tercatat" not in description):
        return [
            {"id": "marketing", "label": "Usulan Marketing",
             "text": _readable(_section(description, "MARKETING_ORIGINAL")), "preview": True},
            {"id": "manager", "label": "Usulan Manager",
             "text": _readable(_section(description, "MANAGER_PROPOSAL")), "preview": True},
        ]
    return [{"id": "approve", "label": "Setujui", "text": "",
             "preview": "PUBLISH_COMMUNITY_CONTENT" in description}]


def _item(db, row) -> dict:
    text = _readable(str(row["description"]))
    if row["worker"] == ROLE_WORKER:
        job = db.get_role_creation_job(row["approval_id"])
        if job:
            enabled = [k for k, v in json.loads(job["permissions_json"]).items() if v]
            text = (f"Nama role: {job['role_name']}\nTujuan: {job['purpose']}\n"
                    f"Permission: {', '.join(enabled) or 'tidak ada'}")
    return {"id": row["approval_id"], "title": row["title"], "worker": row["worker"],
            "created_at": row["created_at"], "expires_at": row["expires_at"],
            "text": text, "options": _options(row)}


def _pending(db):
    now = datetime.now(timezone.utc)
    rows = (db.get_approval(i) for i in db.list_pending_approvals())
    return [r for r in rows if r is not None and datetime.fromisoformat(r["expires_at"]) > now]


def _history(db):
    with db.connect() as con:
        rows = con.execute("""
            SELECT a.status, a.decided_at, a.reason, t.title, t.worker FROM approvals a
            JOIN tasks t USING(task_id) WHERE a.status <> 'PENDING'
            ORDER BY COALESCE(a.decided_at, a.created_at) DESC LIMIT 10""").fetchall()
    return [{**dict(r), "reason": "" if str(r["reason"]).startswith(("OWNER_SELECTED", "AUTO_")) else (r["reason"] or "")}
            for r in rows]


def _task_for(row, option: str):
    title, description = row["title"], str(row["description"])
    if row["worker"] == "AI Manager Proposal":
        title, description = build_handoff(title, description, CHOICES.get(option, CHOICES["manager"]))
    return title, description


def _generate(title: str, description: str):
    from bot.marketing import MarketingBot
    from .inference import InferenceClient

    channel = publish_channel_id()
    if not channel:
        raise ValueError("Channel publikasi Marketing belum dipilih.")
    found = re.findall(r"(?m)^DELIVERABLE_TYPE=(NATIVE_POLL|TEXT_PUBLICATION)\s*$", description)
    writer = SimpleNamespace(ai=InferenceClient(role="marketing"), publish_channel_id=channel)
    return asyncio.run(MarketingBot.generate_marketing_content(
        writer, title, description, expected_channel_id=channel,
        deliverable_type=found[0] if found else "TEXT_PUBLICATION",
    ))


def _channel_name(con_factory) -> str:
    channel = str(publish_channel_id() or "")
    with con_factory() as con:
        row = con.execute("SELECT name FROM cc_channels WHERE id=?", (channel,)).fetchone()
    return "#" + row["name"] if row else channel or "belum diatur"


def register(app, require_roles, db_factory, json_error):
    global _db_factory
    _db_factory = db_factory

    def unavailable(exc):
        app.logger.exception("Approval tidak bisa diproses")
        return json_error(f"Approval tidak bisa dibuka: {type(exc).__name__}: {exc}"[:300], 500)

    @app.get("/api/v1/approvals")
    @require_roles("Owner", "Developer")
    def approvals_list():
        try:
            _, db = _store()
            pending = [_item(db, row) for row in _pending(db)]
            history = _history(db)
        except Exception as exc:
            return unavailable(exc)
        return jsonify({"ok": True, "approvals": pending, "history": history,
                        "can_decide": g.account["role"] == "Owner"})

    @app.post("/api/v1/approvals/<approval_id>/preview")
    @require_roles("Owner")
    def approvals_preview(approval_id):
        body = request.get_json(silent=True) or {}
        option = str(body.get("option", ""))
        _, db = _store()
        row = db.get_approval(approval_id)
        if row is None or row["status"] != "PENDING":
            return json_error("Pengajuan ini tidak lagi menunggu keputusan.", 409)
        if not any(o["id"] == option and o["preview"] for o in _options(row)):
            return json_error("Pengajuan ini tidak punya preview.", 400)
        title, description = _task_for(row, option)
        try:
            content = None if body.get("fresh") else find_draft(title, description)
            content = content or _generate(title, description)
        except Exception as exc:
            logging.exception("Preview approval gagal")
            return json_error(f"Preview gagal dibuat: {exc}"[:1500], 502)
        with db_factory() as con:
            _tables(con)
            con.execute("INSERT OR REPLACE INTO cc_drafts(key,content) VALUES(?,?)",
                        (draft_key(title, description), json.dumps(content, ensure_ascii=False)))
        if isinstance(content, dict):
            text = "📊 " + content["question"] + "\n" + "\n".join("○ " + a for a in content["answers"]) + \
                   f"\n\nBerlangsung {content['duration_hours']} jam"
        else:
            text = content
        return jsonify({"ok": True, "text": text, "channel": _channel_name(db_factory)})

    @app.post("/api/v1/approvals/<approval_id>")
    @require_roles("Owner")
    def approvals_decide(approval_id):
        body = request.get_json(silent=True) or {}
        decision = str(body.get("decision", ""))
        reason = str(body.get("reason", "")).strip()[:1000]
        settings, db = _store()
        row = db.get_approval(approval_id)
        if row is None:
            return json_error("Pengajuan tidak ditemukan.", 404)
        halt = decision == "reject_halt"
        if decision in ("reject", "reject_halt"):
            if len(reason) < 3:
                return json_error("Tulis alasan penolakan (minimal 3 karakter).", 400)
            ok, message = db.decide_approval(
                approval_id, owner_id=settings.owner_id, actor_id=settings.owner_id,
                decision="REJECTED", reason=reason,
                audit_action="MANAGER_PROPOSAL_REJECTED_AND_HALTED" if halt else None)
            if ok and not halt and row["worker"] != ROLE_WORKER:
                with db_factory() as con:
                    _tables(con)
                    con.execute("INSERT OR REPLACE INTO cc_rejections(approval_id,reason) VALUES(?,?)",
                                (approval_id, reason))
        elif any(o["id"] == decision for o in _options(row)):
            ok, message = db.decide_approval(
                approval_id, owner_id=settings.owner_id, actor_id=settings.owner_id,
                decision="APPROVED", reason=CHOICES.get(decision))
        else:
            return json_error("Pilihan tidak dikenal.", 400)
        if not ok:
            return json_error(message, 409)
        return jsonify({"ok": True, "message": message})
