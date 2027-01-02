from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import json
import binascii
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

from ai_workers import (app_ai, app_approvals, app_manager, camat_welcome, cupid_settings, cupid_store,
                        marketing_settings)
from flask import Flask, g, jsonify, request

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("CONTROL_CENTER_DB_PATH", str(ROOT / "data" / "control_center.sqlite3")))
if not DB_PATH.is_absolute():
    DB_PATH = ROOT / DB_PATH
SETUP_PIN = os.getenv("CONTROL_CENTER_SETUP_PIN", "").strip()
TOKEN_TTL = max(300, int(os.getenv("CONTROL_CENTER_TOKEN_TTL", "43200")))
OWNER_PUBLIC_USER_ID = "85171742709"
app = Flask("kota_kita_control_center")
_started = False
_start_lock = threading.Lock()
_PROCESS_STARTED_AT = time.monotonic()

_BOT_RUNTIME_LOCK = threading.Lock()
_BOT_RUNTIME_LABELS = (
    ("pak_camat", "Pak Camat"),
    ("pak_polisi", "Pak Polisi"),
    ("ai_manager", "AI Manager"),
    ("ai_marketing", "AI Marketing"),
    ("pak_cupid", "Pak Cupid"),
    ("kota_fm", "KOTA FM"),
    ("telegram_monitor", "KOTA KITA Monitor"),
)
_HEALTHCHECK_BOT_IDS = {"pak_polisi", "pak_camat", "ai_manager", "ai_marketing"}


def _discover_bot_metadata():
    """Read literal BOT_METADATA declarations without importing or executing bot modules."""
    directory = ROOT / "bot"
    discovered = []
    if not directory.is_dir():
        return discovered
    for path in sorted(directory.glob("*.py")):
        if path.name == "__init__.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            metadata = None
            for node in tree.body:
                if isinstance(node, (ast.Assign, ast.AnnAssign)):
                    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                    if any(isinstance(target, ast.Name) and target.id == "BOT_METADATA" for target in targets):
                        metadata = ast.literal_eval(node.value)
                        break
            if not isinstance(metadata, dict):
                continue
            bot_id = str(metadata.get("id", "")).strip()
            name = str(metadata.get("name", "")).strip()
            if not re.fullmatch(r"[a-z0-9_]{2,64}", bot_id) or not name:
                continue
            icon = metadata.get("icon")
            if icon is not None and not isinstance(icon, str):
                icon = None
            discovered.append({
                "id": bot_id, "name": name, "file": path.name,
                "icon": icon, "enabled": True,
            })
        except (OSError, SyntaxError, ValueError, TypeError):
            app.logger.warning("BOT_METADATA tidak valid atau tidak dapat dibaca: %s", path.name)
    priority = {bot_id: index for index, (bot_id, _) in enumerate(_BOT_RUNTIME_LABELS)}
    discovered.sort(key=lambda item: (priority.get(item["id"], len(priority)), item["name"].lower()))
    return discovered


_BOT_RUNTIME = {
    key: {
        "key": key, "name": name, "status": "unknown",
        "detail": "Belum menerima status dari supervisor bot.",
        "updated_at": None, "discord_user_id": None,
    }
    for key, name in _BOT_RUNTIME_LABELS
}


def set_bot_runtime_status(label, status, detail="", discord_user_id=None):
    """Publish lifecycle state and persist each genuine transition as its own event."""
    key = str(label).strip().lower().replace(" ", "_")
    if status not in {"starting", "connecting", "online", "reconnecting", "offline"}:
        raise ValueError("Invalid bot runtime status")

    bot_name = str(label).strip()
    # Resolve either the stable metadata ID or the display name used by supervisors.
    for metadata in _discover_bot_metadata():
        if key in {metadata["id"], metadata["name"].strip().lower().replace(" ", "_")}:
            key = metadata["id"]
            bot_name = metadata["name"]
            break

    with _BOT_RUNTIME_LOCK:
        state = _BOT_RUNTIME.setdefault(key, {
            "key": key,
            "name": bot_name,
            "status": "unknown",
            "detail": "Belum menerima status dari supervisor bot.",
            "updated_at": None,
            "discord_user_id": None,
        })
        previous_status = state.get("status", "unknown")
        state.update({
            "name": bot_name,
            "status": status,
            "detail": str(detail)[:180],
            "updated_at": int(time.time()),
            "discord_user_id": str(discord_user_id) if discord_user_id else None,
        })

    # Heartbeats/repeated supervisor reports must not flood the event history.
    if previous_status != status:
        labels = {
            "starting": "mulai dijalankan",
            "connecting": "sedang menghubungkan ke Discord",
            "online": "berhasil online",
            "reconnecting": "sedang menyambungkan ulang",
            "offline": "offline",
        }
        level = "info" if status == "online" else (
            "error" if status == "offline" else "warning"
        )
        reason = str(detail).strip() or "Tidak ada keterangan tambahan dari supervisor."
        if status == "offline" and reason.startswith(("Gagal login Discord", "Token Discord duplikat")):
            level = "critical"
        _record_diagnostic(
            level,
            "bot_runtime",
            "runtime_status",
            "BOT_" + status.upper(),
            f"{bot_name} {labels[status]}." + (
                f" Penyebab/keterangan: {reason}" if status in {"offline", "reconnecting"} else ""
            ),
            "",
            "system",
        )
    return True


@contextmanager
def _db(timeout=15):
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=timeout)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
    try:
        with con:
            yield con
    finally:
        con.close()


def _new_public_user_id(con):
    for _ in range(100):
        value = str(secrets.randbelow(90_000_000_000) + 10_000_000_000)
        if not con.execute("SELECT 1 FROM cc_accounts WHERE public_user_id=?", (value,)).fetchone():
            return value
    raise RuntimeError("Tidak dapat membuat ID Pengguna unik setelah beberapa percobaan.")


def _init_db():
    with _db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_accounts (
                account_id TEXT PRIMARY KEY,
                public_user_id TEXT,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                display_name TEXT NOT NULL DEFAULT '',
                profile_photo TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL CHECK(role IN ('Owner','Pengurus','Developer')),
                password_hash TEXT NOT NULL,
                password_salt TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_sessions (
                token_hash TEXT PRIMARY KEY,
                account_id TEXT NOT NULL REFERENCES cc_accounts(account_id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
        """)
        columns = {row["name"] for row in con.execute("PRAGMA table_info(cc_accounts)")}
        if "display_name" not in columns:
            con.execute('ALTER TABLE cc_accounts ADD COLUMN display_name TEXT NOT NULL DEFAULT ""')
        if "profile_photo" not in columns:
            con.execute('ALTER TABLE cc_accounts ADD COLUMN profile_photo TEXT NOT NULL DEFAULT ""')
        if "public_user_id" not in columns:
            con.execute("ALTER TABLE cc_accounts ADD COLUMN public_user_id TEXT")

        # Assign stable public numeric IDs to legacy accounts without changing internal UUIDs.
        rows = con.execute(
            "SELECT account_id,role,public_user_id FROM cc_accounts ORDER BY created_at,account_id"
        ).fetchall()
        owner_fixed_assigned = False
        for row in rows:
            current_id = str(row["public_user_id"] or "")
            if row["role"] == "Owner" and not owner_fixed_assigned:
                collision = con.execute(
                    "SELECT account_id FROM cc_accounts WHERE public_user_id=? AND account_id<>?",
                    (OWNER_PUBLIC_USER_ID, row["account_id"])
                ).fetchone()
                if collision:
                    con.execute("UPDATE cc_accounts SET public_user_id=? WHERE account_id=?",
                                (_new_public_user_id(con), collision["account_id"]))
                if current_id != OWNER_PUBLIC_USER_ID:
                    con.execute("UPDATE cc_accounts SET public_user_id=? WHERE account_id=?",
                                (OWNER_PUBLIC_USER_ID, row["account_id"]))
                owner_fixed_assigned = True
            elif not re.fullmatch(r"[0-9]{11}", current_id):
                con.execute("UPDATE cc_accounts SET public_user_id=? WHERE account_id=?",
                            (_new_public_user_id(con), row["account_id"]))

        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_cc_accounts_public_user_id ON cc_accounts(public_user_id)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_cc_sessions_account ON cc_sessions(account_id)")

        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_setup_sessions (
                token_hash TEXT PRIMARY KEY,
                expires_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_diagnostic_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                level TEXT NOT NULL,
                source TEXT NOT NULL,
                operation TEXT NOT NULL,
                code TEXT NOT NULL,
                message TEXT NOT NULL,
                endpoint TEXT NOT NULL DEFAULT '',
                scope TEXT NOT NULL DEFAULT 'system'
            )
        """)
        con.execute("CREATE INDEX IF NOT EXISTS idx_cc_diagnostic_created ON cc_diagnostic_logs(id DESC)")
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_feature_settings (
                bot_id TEXT NOT NULL,
                feature TEXT NOT NULL,
                data TEXT NOT NULL,
                media BLOB,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (bot_id, feature)
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_role_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                names TEXT NOT NULL,
                permissions TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'MENUNGGU',
                result TEXT NOT NULL DEFAULT ''
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_channels (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL, position INTEGER NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_embed_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                data TEXT NOT NULL,
                media BLOB,
                status TEXT NOT NULL DEFAULT 'MENUNGGU',
                result TEXT NOT NULL DEFAULT ''
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_roles (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, position INTEGER NOT NULL
            )
        """)
        cupid_store.create_tables(con)
        con.execute("CREATE TABLE IF NOT EXISTS cc_buttons (id INTEGER PRIMARY KEY AUTOINCREMENT, config TEXT NOT NULL)")
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_role_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                guild_id TEXT NOT NULL, user_id TEXT NOT NULL, role_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'MENUNGGU', decided_by TEXT NOT NULL DEFAULT ''
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                level TEXT NOT NULL,
                source TEXT NOT NULL,
                operation TEXT NOT NULL,
                code TEXT NOT NULL,
                message TEXT NOT NULL,
                endpoint TEXT NOT NULL DEFAULT ''
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS cc_bot_settings (
                bot_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 1,
                icon TEXT
            )
        """)


def _json_error(message: str, status: int):
    return jsonify({"ok": False, "error": message}), status


@app.after_request
def capture_api_error(response):
    if request.path.startswith("/api/v1/") and response.status_code >= 400:
        scope = "setup" if "/setup/" in request.path or request.path == "/api/v1/health" else "system"
        payload = response.get_json(silent=True) or {}
        message = payload.get("error") or f"Permintaan API gagal (HTTP {response.status_code})."
        _record_diagnostic(
            "error" if response.status_code >= 500 else "warning",
            "backend", request.endpoint or "api",
            f"HTTP_{response.status_code}", message, request.path, scope
        )
    return response

_setup_attempts = {}
_SETUP_SESSION_TTL = 2 * 60 * 60


_NOTIFICATION_TTL = "-7 days"
_BOT_NOTIFICATION_CODES = {"BOT_ONLINE", "BOT_OFFLINE", "BOT_RECONNECTING"}


def _purge_notifications(con):
    con.execute("DELETE FROM cc_notifications WHERE created_at < datetime('now', ?)", (_NOTIFICATION_TTL,))


def _add_notification(con, level, source, operation, code, message, endpoint):
    """Simpan kejadian penting. Terpisah dari log agar Hapus Semua tidak menghapus log."""
    _purge_notifications(con)
    if source.lower() in {"auth", "login"} or any(w in operation.lower() for w in ("auth", "login")):
        return
    if source == "bot_runtime":
        if code not in _BOT_NOTIFICATION_CODES:
            return
    elif code != "APPROVAL_PENDING":
        if level.lower() not in {"error", "critical", "fatal"}:
            return
        # Galat yang sama dan berulang (mis. polling gagal) cukup sekali per 10 menit.
        if con.execute(
            "SELECT 1 FROM cc_notifications WHERE code=? AND message=? AND created_at > datetime('now','-10 minutes')",
            (code, message),
        ).fetchone():
            return
    con.execute(
        "INSERT INTO cc_notifications(level,source,operation,code,message,endpoint) VALUES(?,?,?,?,?,?)",
        (level, source, operation, code, message, endpoint),
    )


def _event_category(row):
    if row["level"].lower() in {"critical", "fatal"}:
        return "fatal"
    if row["source"] in {"bot_runtime", "bot"}:
        return "bot"
    if row["source"] in {"backend", "api"} or row["endpoint"]:
        return "api"
    return "sistem"


def _event_dict(row):
    item = {**dict(row), "category": _event_category(row)}
    if item["level"].lower() == "info":  # juga membersihkan catatan lama
        item["message"] = item["message"].split(" Penyebab/keterangan:", 1)[0]
    return item


def _record_diagnostic(level, source, operation, code, message, endpoint="", scope="system"):
    safe_message = str(message)[:2000]
    safe_endpoint = str(endpoint).split("?", 1)[0][:200]
    try:
        with _db(timeout=0.5) as con:
            con.execute("""
                INSERT INTO cc_diagnostic_logs(level,source,operation,code,message,endpoint,scope)
                VALUES(?,?,?,?,?,?,?)
            """, (str(level)[:12], str(source)[:24], str(operation)[:64],
                  str(code)[:64], safe_message, safe_endpoint, str(scope)[:16]))
            con.execute("""
                DELETE FROM cc_diagnostic_logs
                WHERE id NOT IN (SELECT id FROM cc_diagnostic_logs ORDER BY id DESC LIMIT 1000)
            """)
            _add_notification(con, str(level)[:12], str(source)[:24], str(operation)[:64],
                              str(code)[:64], safe_message, safe_endpoint)
    except Exception:
        app.logger.exception("Failed to persist Control Center diagnostic event")


def _setup_session_valid(token):
    if not token or len(token) > 4096:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    with _db() as con:
        row = con.execute(
            "SELECT expires_at FROM cc_setup_sessions WHERE token_hash=?", (digest,)
        ).fetchone()
        return bool(row and row["expires_at"] >= int(time.time()))


def _diagnostic_access():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    account = _current_account()
    if account and account["role"] in {"Owner", "Developer"}:
        return account["role"]
    if _setup_session_valid(token):
        return "Setup"
    return None


def _secret(con):
    row = con.execute("SELECT value FROM cc_meta WHERE key='token_secret'").fetchone()
    if row:
        return row["value"].encode("utf-8")
    secret = secrets.token_urlsafe(48)
    con.execute("INSERT INTO cc_meta(key,value) VALUES('token_secret',?)", (secret,))
    return secret.encode("utf-8")


def _hash_password(password: str, salt: bytes | None = None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return base64.urlsafe_b64encode(digest).decode(), base64.urlsafe_b64encode(salt).decode()


def _verify_password(password: str, encoded_hash: str, encoded_salt: str):
    try:
        salt = base64.urlsafe_b64decode(encoded_salt.encode())
        actual = _hash_password(password, salt)[0]
        return hmac.compare_digest(actual, encoded_hash)
    except (ValueError, TypeError):
        return False


def _issue_session(account_id: str):
    now = int(time.time())
    with _db() as con:
        secret = _secret(con)
        payload = base64.urlsafe_b64encode(json.dumps({
            "sub": account_id, "iat": now, "exp": now + TOKEN_TTL,
            "nonce": secrets.token_urlsafe(12)
        }, separators=(",", ":")).encode()).decode().rstrip("=")
        signature = hmac.new(secret, payload.encode(), hashlib.sha256).digest()
        token = payload + "." + base64.urlsafe_b64encode(signature).decode().rstrip("=")
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        con.execute("INSERT INTO cc_sessions(token_hash,account_id,expires_at,created_at) VALUES(?,?,?,?)",
                    (token_hash, account_id, now + TOKEN_TTL, now))
    return token


def _current_account():
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    if not token or len(token) > 4096:
        return None
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with _db() as con:
        row = con.execute("""
            SELECT a.account_id,a.public_user_id,a.username,a.display_name,a.profile_photo,a.role,a.active,a.created_at,s.expires_at
            FROM cc_sessions s JOIN cc_accounts a ON a.account_id=s.account_id
            WHERE s.token_hash=?
        """, (token_hash,)).fetchone()
        if not row or not row["active"] or row["expires_at"] < int(time.time()):
            return None
        return dict(row)


def require_roles(*roles):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            account = _current_account()
            if not account:
                return _json_error("Sesi tidak valid atau sudah berakhir. Silakan login kembali.", 401)
            if roles and account["role"] not in roles:
                return _json_error("Akses ditolak untuk role akun ini.", 403)
            g.account = account
            return fn(*args, **kwargs)
        return wrapped
    return decorator


app_approvals.register(app, require_roles, lambda: _db(timeout=5), _json_error)
app_ai.register(app, require_roles, _json_error)
app_manager.register(app, require_roles, lambda: _db(timeout=5), _json_error)


def save_draft(key, content):
    with _db(timeout=5) as con:
        app_approvals._tables(con)
        con.execute("INSERT OR REPLACE INTO cc_drafts(key,content) VALUES(?,?)",
                    (key, json.dumps(content, ensure_ascii=False)))


def notify_approval(title):
    with _db(timeout=2) as con:
        _add_notification(con, "info", "ai_marketing", "approval", "APPROVAL_PENDING",
                          f"Menunggu persetujuan: {title}"[:500], "")


@app.get("/")
def root():
    return jsonify({"service": "KOTA KITA Control Center API", "status": "online", "api": "/api/v1/health"})


@app.get("/api/v1/health")
def health():
    try:
        _init_db()
        with _db() as con:
            owner_count = con.execute("SELECT COUNT(*) FROM cc_accounts WHERE role='Owner'").fetchone()[0]
        return jsonify({
            "ok": True, "service": "KOTA KITA Control Center API",
            "status": "online", "setup_required": owner_count == 0,
            "version": 1
        })
    except Exception as exc:
        app.logger.exception("Control Center health check failed (DATABASE_UNAVAILABLE)")
        return _json_error("Backend aktif, tetapi database Control Center tidak dapat diakses.", 503)


def _read_healthchecks_state(bot_name):
    """Read the existing Telegram Monitor cache; never expose Healthchecks credentials."""
    configured = os.getenv("TELEGRAM_MONITOR_DB_PATH", "data/telegram_monitor.sqlite3")
    db_path = Path(configured)
    if not db_path.is_absolute():
        db_path = ROOT / db_path
    if not db_path.is_file():
        return {"status": "unknown", "last_ping": None, "updated_at": None, "stale": True}

    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=1) as con:
            con.row_factory = sqlite3.Row
            row = con.execute("""
                SELECT status, last_ping, updated_at,
                       (julianday('now') - julianday(updated_at)) * 86400 AS age_seconds
                FROM check_state WHERE check_name=?
            """, (bot_name,)).fetchone()
        if row is None:
            return {"status": "unknown", "last_ping": None, "updated_at": None, "stale": True}

        try:
            poll_seconds = int(os.getenv("TELEGRAM_MONITOR_POLL_SECONDS", "60"))
        except ValueError:
            poll_seconds = 60
        stale_after = max(180, min(900, poll_seconds * 3))
        age = row["age_seconds"]
        stale = age is None or age > stale_after
        status = str(row["status"] or "unknown").lower()
        if status not in {"up", "grace", "down", "paused", "new"}:
            status = "unknown"
        if stale:
            status = "unknown"
        return {
            "status": status,
            "last_ping": row["last_ping"],
            "updated_at": row["updated_at"],
            "stale": stale,
        }
    except (sqlite3.Error, OSError, ValueError):
        app.logger.exception("Could not read cached Healthchecks state for %s", bot_name)
        return {"status": "unknown", "last_ping": None, "updated_at": None, "stale": True}


@app.get("/api/v1/bots/status")
def bot_runtime_status():
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    account = _current_account()
    if not account and not _setup_session_valid(token):
        return _json_error("Silakan login untuk melihat status bot.", 401)

    with _BOT_RUNTIME_LOCK:
        runtime_by_id = {key: dict(value) for key, value in _BOT_RUNTIME.items()}

    discovered = _discover_bot_metadata()
    with _db() as con:
        settings = {
            row["bot_id"]: dict(row)
            for row in con.execute("SELECT bot_id, enabled, icon FROM cc_bot_settings")
        }

    bots = []
    for metadata in discovered:
        bot_id = metadata["id"]
        setting = settings.get(bot_id, {})
        enabled = bool(setting.get("enabled", metadata["enabled"]))
        icon = setting.get("icon") if setting.get("icon") is not None else metadata["icon"]
        runtime = runtime_by_id.get(bot_id, {})
        runtime_status = runtime.get("status", "unknown")
        heartbeat_status = None
        heartbeat_last_ping = None
        heartbeat_updated_at = None
        if not enabled:
            status = "offline"
            detail = "Bot dinonaktifkan."
        elif runtime_status == "offline":
            status = "offline"
            detail = runtime.get("detail") or "Supervisor melaporkan bot tidak aktif."
        elif runtime_status == "unknown":
            status = "unknown"
            detail = runtime.get("detail") or "Belum ada laporan runtime dari supervisor bot."
        elif bot_id in _HEALTHCHECK_BOT_IDS:
            heartbeat = _read_healthchecks_state(metadata["name"])
            heartbeat_status = heartbeat["status"]
            heartbeat_last_ping = heartbeat["last_ping"]
            heartbeat_updated_at = heartbeat["updated_at"]
            # Discord runtime is authoritative. Healthchecks is supplemental:
            # missing, stale, delayed, or failed pings must not override a ready client.
            status = runtime_status
            detail = runtime.get("detail", "")
            heartbeat_label = {
                "up": "UP", "grace": "GRACE (heartbeat terlambat)",
                "down": "DOWN", "paused": "PAUSED", "new": "NEW",
                "unknown": "UNKNOWN",
            }.get(heartbeat_status, "UNKNOWN")
            detail = (detail + " " if detail else "") + f"Healthchecks tambahan: {heartbeat_label}."
            if heartbeat["stale"]:
                detail += " Data Healthchecks belum diperbarui; status Discord tetap mengikuti runtime bot."
        else:
            status = runtime_status if runtime_status in {"starting", "connecting", "online", "reconnecting"} else "offline"
            detail = runtime.get("detail", "")

        bots.append({
            "id": bot_id,
            "key": bot_id,
            "name": metadata["name"],
            "file": metadata["file"],
            "icon": icon,
            "enabled": enabled,
            "status": status,
            "runtime_status": runtime_status,
            "detail": str(detail)[:300],
            "heartbeat_status": heartbeat_status,
            "heartbeat_last_ping": heartbeat_last_ping,
            "heartbeat_updated_at": heartbeat_updated_at,
            "updated_at": runtime.get("updated_at"),
            "discord_user_id": runtime.get("discord_user_id"),
        })

    return jsonify({
        "ok": True, "bots": bots, "bot_count": len(bots),
        "online_count": sum(1 for bot in bots if bot["status"] == "online"),
        "offline_count": sum(1 for bot in bots if bot["status"] == "offline"),
        "updated_at": int(time.time()),
        "uptime_seconds": max(0, int(time.monotonic() - _PROCESS_STARTED_AT)),
    })

@app.patch("/api/v1/bots/<bot_id>/settings")
@require_roles("Owner", "Developer")
def update_bot_settings(bot_id):
    bot = next((item for item in _discover_bot_metadata() if item["id"] == bot_id), None)
    if bot is None:
        return _json_error("Bot tidak ditemukan di folder server/bot.", 404)
    body = request.get_json(silent=True) or {}
    with _db() as con:
        current = con.execute(
            "SELECT enabled, icon FROM cc_bot_settings WHERE bot_id=?", (bot_id,)
        ).fetchone()
        enabled = bool(current["enabled"]) if current else True
        icon = current["icon"] if current else None
        if "enabled" in body:
            if not isinstance(body["enabled"], bool):
                return _json_error("enabled harus berupa boolean.", 400)
            enabled = body["enabled"]
        if "icon" in body:
            icon = body["icon"]
            if icon is not None and (
                not isinstance(icon, str) or len(icon) > 1_000_000
            ):
                return _json_error("Icon harus berupa teks gambar yang valid atau null.", 400)
        con.execute("""
            INSERT INTO cc_bot_settings(bot_id, enabled, icon)
            VALUES(?,?,?)
            ON CONFLICT(bot_id) DO UPDATE SET enabled=excluded.enabled, icon=excluded.icon
        """, (bot_id, int(enabled), icon))
    return jsonify({"ok": True, "bot": {"id": bot_id, "enabled": enabled, "icon": icon}})


@app.get("/api/v1/setup/status")
def setup_status():
    with _db() as con:
        count = con.execute("SELECT COUNT(*) FROM cc_accounts WHERE role='Owner'").fetchone()[0]
    return jsonify({"ok": True, "owner_exists": count > 0, "setup_available": count == 0 and bool(SETUP_PIN)})


@app.post("/api/v1/setup/session")
def setup_session():
    if not SETUP_PIN:
        return _json_error("CONTROL_CENTER_SETUP_PIN belum diatur di environment server.", 503)
    now = int(time.time())
    client = request.remote_addr or "unknown"
    attempts = _setup_attempts.get(client, [])
    attempts = [stamp for stamp in attempts if now - stamp < 900]
    if len(attempts) >= 5:
        _setup_attempts[client] = attempts
        _record_diagnostic("warning", "auth", "setup_session", "SETUP_RATE_LIMIT",
                           "Terlalu banyak percobaan PIN Setup.", scope="setup")
        return _json_error("Terlalu banyak percobaan. Coba lagi 15 menit kemudian.", 429)
    body = request.get_json(silent=True) or {}
    if not hmac.compare_digest(str(body.get("setup_pin", "")), SETUP_PIN):
        attempts.append(now)
        _setup_attempts[client] = attempts
        _record_diagnostic("warning", "auth", "setup_session", "SETUP_PIN_INVALID",
                           "PIN Setup tidak valid.", scope="setup")
        return _json_error("PIN Setup tidak valid.", 401)
    _setup_attempts.pop(client, None)
    token = secrets.token_urlsafe(40)
    digest = hashlib.sha256(token.encode()).hexdigest()
    with _db() as con:
        con.execute("INSERT INTO cc_setup_sessions(token_hash,expires_at,created_at) VALUES(?,?,?)",
                    (digest, now + _SETUP_SESSION_TTL, now))
    _record_diagnostic("info", "auth", "setup_session", "SETUP_AUTH_OK",
                       "Sesi Setup berhasil dibuka.", scope="setup")
    return jsonify({"ok": True, "token": token, "expires_in": _SETUP_SESSION_TTL})


@app.get("/api/v1/diagnostics")
def diagnostics_list():
    access = _diagnostic_access()
    if not access:
        return _json_error("Akses log diagnostik ditolak.", 403)
    limit = min(200, max(1, request.args.get("limit", default=100, type=int)))
    with _db() as con:
        if access == "Setup":
            rows = con.execute("""
                SELECT id,created_at,level,source,operation,code,message,endpoint
                FROM cc_diagnostic_logs
                WHERE scope='setup'
                  AND lower(source) NOT IN ('auth', 'login')
                  AND lower(operation) NOT LIKE '%login%'
                  AND lower(operation) NOT LIKE '%auth%'
                ORDER BY id DESC LIMIT ?
            """, (limit,)).fetchall()
        else:
            rows = con.execute("""
                SELECT id,created_at,level,source,operation,code,message,endpoint
                FROM cc_diagnostic_logs
                WHERE lower(source) NOT IN ('auth', 'login')
                  AND lower(operation) NOT LIKE '%login%'
                  AND lower(operation) NOT LIKE '%auth%'
                ORDER BY id DESC LIMIT ?
            """, (limit,)).fetchall()
    return jsonify({"ok": True, "logs": [_event_dict(row) for row in rows]})


@app.get("/api/v1/notifications")
@require_roles("Owner", "Pengurus", "Developer")
def notifications_list():
    limit = min(100, max(1, request.args.get("limit", default=50, type=int)))
    with _db() as con:
        _purge_notifications(con)
        rows = con.execute("""
            SELECT id,created_at,level,source,operation,code,message,endpoint
            FROM cc_notifications ORDER BY id DESC LIMIT ?
        """, (limit,)).fetchall()
    return jsonify({"ok": True, "notifications": [_event_dict(row) for row in rows]})


@app.delete("/api/v1/notifications")
@require_roles("Owner", "Pengurus", "Developer")
def notifications_clear():
    with _db() as con:
        deleted = con.execute("DELETE FROM cc_notifications").rowcount
    return jsonify({"ok": True, "deleted": deleted})


def _schema(bot_id):
    """Modul skema pengaturan milik satu bot."""
    if bot_id == "ai_marketing":
        return SimpleNamespace(features=marketing_settings.marketing_features)
    if bot_id == "ai_manager":
        return SimpleNamespace(features=marketing_settings.manager_features)
    return cupid_settings if bot_id == "pak_cupid" else camat_welcome


def get_feature(bot_id, feature):
    """Nilai aktif (default + tersimpan) dan media. Dipakai API dan bot."""
    values = {key: default for key, _, _, default in _schema(bot_id).features()[feature]["fields"]}
    row = None
    try:
        with _db(timeout=2) as con:
            row = con.execute("SELECT data,media FROM cc_feature_settings WHERE bot_id=? AND feature=?",
                              (bot_id, feature)).fetchone()
    except sqlite3.Error:
        app.logger.exception("Gagal membaca pengaturan %s/%s; memakai default", bot_id, feature)
    if row:
        values.update({k: v for k, v in json.loads(row["data"]).items() if k in values})
    return values, (row["media"] if row else None)


def _decode_media(value):
    try:
        data = base64.b64decode(str(value), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("Data gambar tidak valid.") from exc
    return data, camat_welcome.check_media(data)


_SETTINGS_ROUTE = "/api/v1/settings/bots/<bot_id>"
_SETTINGS_BOTS = ("pak_camat", "pak_cupid", "ai_marketing", "ai_manager")  # bot yang sudah punya pengaturan


def _options(kind):
    """Pilihan channel dari daftar yang dikirim Pak Camat."""
    with _db() as con:
        rows = con.execute("SELECT id,name FROM cc_channels ORDER BY position").fetchall()
    return [{"id": row["id"], "name": "#" + row["name"]} for row in rows]


@app.get(_SETTINGS_ROUTE)
@require_roles("Owner", "Developer")
def camat_settings_list(bot_id):
    from ai_workers.role_creation import PERMISSION_LABELS
    result = []
    specs = _schema(bot_id).features() if bot_id in _SETTINGS_BOTS else {}
    for feature, spec in specs.items():
        values, media = get_feature(bot_id, feature)
        item = {
            "id": feature, "name": spec["name"], "hint": spec["hint"], "kind": spec["kind"],
            "has_media": spec["media"], "media_hint": spec["media_hint"], "preview": spec["preview"],
            "saved_media": bool(media),
            "fields": [{"key": k, "label": label, "type": kind, "value": values[k],
                        **({"options": _options(kind)} if kind == "channel" else {})}
                       for k, label, kind, _ in spec["fields"]],
        }
        if spec["kind"] == "role_batch":
            item["permissions"] = [{"key": k, "label": v} for k, v in PERMISSION_LABELS.items()]
        result.append(item)
    return jsonify({"ok": True, "features": result})


def _validated_values(feature, spec, current, incoming):
    values = dict(current)
    for key, label, kind, _ in spec["fields"]:
        if key not in incoming:
            continue
        value = incoming[key]
        if kind == "toggle":
            if not isinstance(value, bool):
                raise ValueError(f"{label} harus aktif/nonaktif.")
        elif kind == "channel":
            value = str(value).strip()
            if value and not re.fullmatch(r"[0-9]{15,22}", value):
                raise ValueError(f"{label} tidak valid.")
        elif kind == "command":
            value = str(value).strip().lower()
            if not re.fullmatch(r"[a-z0-9_!.\-]{2,24}", value):
                raise ValueError(f"{label}: satu kata 2-24 karakter tanpa spasi.")
        else:
            limit = 100 if kind == "text" else 1800
            if not isinstance(value, str) or not value.strip() or len(value) > limit:
                raise ValueError(f"{label} wajib diisi, maksimal {limit} karakter.")
        values[key] = value
    return values


def _check_commands(feature, values):
    used = set(camat_welcome.RESERVED_COMMANDS)
    for name in camat_welcome.command_names():
        other, key = name.split(".")
        if other != feature:
            used.add(get_feature("pak_camat", other)[0][key])
    for key, _, kind, _ in camat_welcome.features()[feature]["fields"]:
        if kind == "command":
            if values[key] in used:
                raise ValueError(f"Perintah '{values[key]}' sudah dipakai fitur lain.")
            used.add(values[key])


@app.put(_SETTINGS_ROUTE + "/<feature>")
@require_roles("Owner", "Developer")
def camat_settings_save(bot_id, feature):
    spec = _schema(bot_id).features().get(feature) if bot_id in _SETTINGS_BOTS else None
    if not spec:
        return _json_error("Fitur tidak dikenal.", 404)
    body = request.get_json(silent=True) or {}
    current, media = get_feature(bot_id, feature)
    try:
        values = _validated_values(feature, spec, current, body.get("values", {}))
        if bot_id == "pak_camat":
            _check_commands(feature, values)
        if bot_id == "ai_marketing":
            marketing_settings.check_values(values)
        if spec["media"] and "media" in body:
            media = _decode_media(body["media"])[0] if body["media"] else None
    except ValueError as exc:
        return _json_error(str(exc), 400)
    with _db() as con:
        con.execute("""
            INSERT INTO cc_feature_settings(bot_id,feature,data,media) VALUES(?,?,?,?)
            ON CONFLICT(bot_id,feature) DO UPDATE SET data=excluded.data, media=excluded.media,
                updated_at=CURRENT_TIMESTAMP
        """, (bot_id, feature, json.dumps(values, ensure_ascii=False), media))
    return jsonify({"ok": True})


@app.post(_SETTINGS_ROUTE + "/<feature>/preview")
@require_roles("Owner", "Developer")
def camat_settings_preview(bot_id, feature):
    spec = _schema(bot_id).features().get(feature) if bot_id in _SETTINGS_BOTS else None
    if not spec or not spec["preview"]:
        return _json_error("Fitur ini tidak punya preview.", 404)
    body = request.get_json(silent=True) or {}
    values, media = get_feature(bot_id, feature)
    try:
        values = _validated_values(feature, spec, values, body.get("values", {}))
        if "media" in body:
            media = _decode_media(body["media"])[0] if body["media"] else None
        text, image, extension = _schema(bot_id).preview(feature, values, media)
    except ValueError as exc:
        return _json_error(str(exc), 400)
    except Exception as exc:
        app.logger.exception("Preview %s gagal", feature)
        return _json_error(f"Preview gagal dibuat: {type(exc).__name__}", 500)
    return jsonify({"ok": True, "text": text, "mime": "image/" + extension if image else "",
                    "image": base64.b64encode(image).decode() if image else ""})


@app.get("/api/v1/settings/bots/pak_camat/role-jobs")
@require_roles("Owner")
def camat_role_jobs():
    with _db() as con:
        rows = con.execute("SELECT id,created_at,status,result FROM cc_role_jobs ORDER BY id DESC LIMIT 5").fetchall()
    return jsonify({"ok": True, "jobs": [dict(row) for row in rows]})


@app.post("/api/v1/settings/bots/pak_camat/role-jobs")
@require_roles("Owner")
def camat_role_job_create():
    from ai_workers.role_creation import PERMISSION_LABELS
    body = request.get_json(silent=True) or {}
    names = list(dict.fromkeys(str(n).strip() for n in body.get("names", []) if str(n).strip()))
    permissions = body.get("permissions", [])
    if not 1 <= len(names) <= 20 or any(len(n) > 100 for n in names):
        return _json_error("Isi 1 sampai 20 nama role, masing-masing maksimal 100 karakter.", 400)
    # Administrator sengaja tidak bisa diberikan dari aplikasi.
    if not isinstance(permissions, list) or any(p not in PERMISSION_LABELS for p in permissions):
        return _json_error("Permission tidak dikenal.", 400)
    with _db() as con:
        con.execute("INSERT INTO cc_role_jobs(names,permissions) VALUES(?,?)",
                    (json.dumps(names, ensure_ascii=False), json.dumps(permissions)))
    return jsonify({"ok": True})


def claim_role_job():
    """Dipakai Pak Camat. Antrean lebih dari 10 menit dibatalkan agar tidak dibuat mendadak."""
    with _db(timeout=2) as con:
        con.execute("""UPDATE cc_role_jobs SET status='BATAL', result='Pak Camat tidak aktif saat diminta.'
                       WHERE status='MENUNGGU' AND created_at < datetime('now','-10 minutes')""")
        row = con.execute("SELECT * FROM cc_role_jobs WHERE status='MENUNGGU' ORDER BY id LIMIT 1").fetchone()
        if not row or con.execute("UPDATE cc_role_jobs SET status='DIPROSES' WHERE id=? AND status='MENUNGGU'",
                                  (row["id"],)).rowcount != 1:
            return None
    return {"id": row["id"], "names": json.loads(row["names"]), "permissions": json.loads(row["permissions"])}


def finish_role_job(job_id, result):
    with _db() as con:
        con.execute("UPDATE cc_role_jobs SET status='SELESAI', result=? WHERE id=?", (result[:1500], job_id))


@app.get("/api/v1/settings/bots/pak_camat/embed")
@require_roles("Owner")
def camat_embed_info():
    with _db() as con:
        channels = con.execute("SELECT id,name,category FROM cc_channels ORDER BY position").fetchall()
        jobs = con.execute("SELECT id,created_at,status,result FROM cc_embed_jobs ORDER BY id DESC LIMIT 5").fetchall()
        roles = con.execute("SELECT id,name FROM cc_roles ORDER BY position DESC").fetchall()
    return jsonify({"ok": True, "channels": [dict(r) for r in channels], "jobs": [dict(r) for r in jobs],
                    "roles": [dict(r) for r in roles]})


def _clean_buttons(con, raw, nested=False):
    """Periksa daftar tombol dari aplikasi; hanya kolom yang dipakai yang disimpan."""
    if not isinstance(raw, list) or len(raw) > 25:
        raise ValueError("Maksimal 25 tombol.")
    buttons = []
    for number, item in enumerate(raw, 1):
        item = item if isinstance(item, dict) else {}
        label = str(item.get("label") or "").strip()
        action = item.get("action")
        style = item.get("style") or "blue"
        if not 1 <= len(label) <= 80:
            raise ValueError(f"Tombol {number}: teks tombol 1-80 karakter.")
        if style not in ("blue", "grey", "green", "red"):
            raise ValueError(f"Tombol {number}: warna tidak dikenal.")
        button = {"label": label, "style": style, "action": action}
        if action == "reply":
            button["text"] = str(item.get("text") or "").strip()
            if not 1 <= len(button["text"]) <= 1800:
                raise ValueError(f"Tombol {number}: isi balasan 1-1800 karakter.")
            if item.get("buttons"):
                if nested:
                    raise ValueError("Tombol lanjutan hanya boleh satu tingkat.")
                button["buttons"] = _clean_buttons(con, item["buttons"], nested=True)
        elif action == "link":
            button["url"] = str(item.get("url") or "").strip()
            if len(button["url"]) > 512 or not re.fullmatch(r"https?://[^\s]+\.[^\s]+", button["url"]):
                raise ValueError(f"Tombol {number}: alamat link harus diawali https://.")
        elif action == "role_add":
            allowed = {row["id"] for row in con.execute("SELECT id FROM cc_roles")}
            chosen = item.get("roles") if isinstance(item.get("roles"), list) else []
            button["roles"] = list(dict.fromkeys(str(value) for value in chosen))
            if not 1 <= len(button["roles"]) <= 25 or not set(button["roles"]) <= allowed:
                raise ValueError(f"Tombol {number}: pilih 1-25 role yang boleh diminta.")
            button["channel_id"] = str(item.get("channel_id") or "")
            if not con.execute("SELECT 1 FROM cc_channels WHERE id=?", (button["channel_id"],)).fetchone():
                raise ValueError(f"Tombol {number}: pilih channel verifikasi.")
        elif action != "role_remove":
            raise ValueError(f"Tombol {number}: pilih fungsi tombol.")
        buttons.append(button)
    return buttons


def _footer_icon(body):
    """Ikon footer dikecilkan menjadi PNG persegi 128 px, dalam Base64."""
    if not body.get("footer_icon"):
        return ""
    media = _decode_media(body["footer_icon"])[0]
    return base64.b64encode(camat_welcome.square_icon(media)).decode()


def _message_media(body):
    """Gambar/GIF yang akan dikirim, sudah diberi tulisan neon bila diminta."""
    if not body.get("media"):
        return None
    media = _decode_media(body["media"])[0]
    overlay = str(body.get("overlay_text") or "").strip()
    if len(overlay) > 80:
        raise ValueError("Tulisan pada gambar maksimal 80 karakter.")
    if overlay:
        try:
            media = camat_welcome.render_neon(media, overlay)[0]
        except Exception as exc:
            app.logger.exception("Tulisan neon gagal dibuat")
            raise ValueError("Tulisan pada gambar gagal dibuat. Coba gambar lain.") from exc
        if len(media) > 8 * 1024 * 1024:
            raise ValueError("Hasil GIF terlalu besar. Pakai GIF yang lebih pendek atau kecil.")
    return media


@app.post("/api/v1/settings/bots/pak_camat/embed/preview")
@require_roles("Owner")
def camat_embed_preview():
    try:
        media = _message_media(request.get_json(silent=True) or {})
        mime = camat_welcome.check_media(media) if media and len(media) <= 4 * 1024 * 1024 else ""
    except ValueError as exc:
        return _json_error(str(exc), 400)
    return jsonify({"ok": True, "mime": mime, "image": base64.b64encode(media).decode() if media else ""})


@app.post("/api/v1/settings/bots/pak_camat/embed")
@require_roles("Owner")
def camat_embed_send():
    body = request.get_json(silent=True) or {}
    data = {key: str(body.get(key) or "").strip()
            for key in ("channel_id", "title", "description", "color", "footer")}
    data["embed"] = body.get("embed", True) is not False
    if not data["embed"]:  # pesan biasa hanya berisi teks dan gambar
        data["title"] = data["footer"] = ""
    limits = (("title", "Judul", 256), ("description", "Isi pesan", 4000 if data["embed"] else 2000),
              ("footer", "Footer", 200))
    for key, label, limit in limits:
        if len(data[key]) > limit:
            return _json_error(f"{label} maksimal {limit} karakter.", 400)
    link = str(body.get("message_link") or "").strip()
    data["action"] = "edit" if link else "send"
    data["keep_image"] = bool(link) and body.get("keep_image") is True
    if link:
        target = _MESSAGE_LINK.fullmatch(link)
        if not target:
            return _json_error("Link pesan tidak valid.", 400)
        data["guild_id"], data["channel_id"], data["message_id"] = target.groups()
    if not data["title"] and not data["description"] and not body.get("media") and not data["keep_image"]:
        return _json_error("Isi pesan atau tambahkan gambar.", 400)
    data["color"] = data["color"] or "#5865F2"
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", data["color"]):
        return _json_error("Warna harus berformat #RRGGBB.", 400)
    data["keep_footer_icon"] = bool(link) and body.get("keep_footer_icon") is True
    try:
        media = _message_media(body)
        data["footer_icon"] = _footer_icon(body) if data["embed"] else ""
    except ValueError as exc:
        return _json_error(str(exc), 400)
    if data["embed"] and (data["footer_icon"] or data["keep_footer_icon"]) and not data["footer"]:
        return _json_error("Isi teks footer. Discord tidak menampilkan ikon footer tanpa teks.", 400)
    with _db() as con:
        if not link and not con.execute("SELECT 1 FROM cc_channels WHERE id=?", (data["channel_id"],)).fetchone():
            return _json_error("Pilih channel tujuan.", 400)
        try:
            # None berarti tombol lama dibiarkan (hanya mungkin saat mengedit).
            data["buttons"] = None
            if not data["embed"]:
                data["buttons"] = []
            elif "buttons" in body:
                data["buttons"] = _clean_buttons(con, body["buttons"])
        except ValueError as exc:
            return _json_error(str(exc), 400)
        data["voting"] = not link and body.get("voting") is True
        data["thread_name"] = "" if link else str(body.get("thread_name") or "").strip()
        if len(data["thread_name"]) > 100:
            return _json_error("Judul thread maksimal 100 karakter.", 400)
        job_id = _new_embed_job(con, data, media)
    return jsonify({"ok": True, "id": job_id})


_MESSAGE_LINK = re.compile(
    r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/channels/([0-9]+)/([0-9]+)/([0-9]+)/?")


def _new_embed_job(con, data, media=None):
    # Gambar pesan yang pernah dimuat tidak perlu disimpan lama.
    con.execute("UPDATE cc_embed_jobs SET media=NULL WHERE status!='MENUNGGU' AND created_at < datetime('now','-1 hour')")
    return con.execute("INSERT INTO cc_embed_jobs(data,media) VALUES(?,?)",
                       (json.dumps(data, ensure_ascii=False), media)).lastrowid


@app.post("/api/v1/settings/bots/pak_camat/embed/load")
@require_roles("Owner")
def camat_embed_load():
    link = str((request.get_json(silent=True) or {}).get("message_link") or "").strip()
    target = _MESSAGE_LINK.fullmatch(link)
    if not target:
        return _json_error("Link pesan tidak valid. Salin lewat 'Salin Tautan Pesan' di Discord.", 400)
    data = dict(zip(("guild_id", "channel_id", "message_id"), target.groups()), action="load")
    with _db() as con:
        return jsonify({"ok": True, "id": _new_embed_job(con, data)})


@app.get("/api/v1/settings/bots/pak_camat/embed/jobs/<int:job_id>")
@require_roles("Owner")
def camat_embed_job_status(job_id):
    with _db() as con:
        row = con.execute("SELECT * FROM cc_embed_jobs WHERE id=?", (job_id,)).fetchone()
    if not row:
        return _json_error("Permintaan tidak ditemukan.", 404)
    data = json.loads(row["data"])
    done_load = data.get("action") == "load" and row["status"] == "SELESAI"
    return jsonify({"ok": True, "status": row["status"], "result": row["result"],
                    "message": data.get("loaded") if done_load else None,
                    "image": base64.b64encode(row["media"]).decode() if done_load and row["media"] else ""})


def finish_load_job(job_id, loaded=None, image=None, error=""):
    with _db() as con:
        row = con.execute("SELECT data FROM cc_embed_jobs WHERE id=?", (job_id,)).fetchone()
        data = json.loads(row["data"])
        data["loaded"] = loaded
        con.execute("UPDATE cc_embed_jobs SET status=?, result=?, data=?, media=? WHERE id=?",
                    ("SELESAI" if loaded else "GAGAL", error[:500], json.dumps(data, ensure_ascii=False),
                     image, job_id))


def publish_roles(roles):
    """Dipakai Pak Camat: role yang boleh diminta lewat tombol."""
    with _db(timeout=2) as con:
        con.execute("DELETE FROM cc_roles")
        con.executemany("INSERT INTO cc_roles(id,name,position) VALUES(?,?,?)",
                        [(r["id"], r["name"], r["position"]) for r in roles])


def save_buttons(buttons):
    with _db() as con:
        return [con.execute("INSERT INTO cc_buttons(config) VALUES(?)",
                            (json.dumps(button, ensure_ascii=False),)).lastrowid for button in buttons]


def get_button(button_id):
    with _db(timeout=2) as con:
        row = con.execute("SELECT config FROM cc_buttons WHERE id=?", (button_id,)).fetchone()
    return json.loads(row["config"]) if row else None


def create_role_request(guild_id, user_id, role_id):
    """Nomor permintaan baru, atau None bila permintaan yang sama masih menunggu."""
    key = (str(guild_id), str(user_id), str(role_id))
    with _db() as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM cc_role_requests WHERE guild_id=? AND user_id=? AND role_id=? "
                       "AND status='MENUNGGU'", key).fetchone():
            return None
        return con.execute("INSERT INTO cc_role_requests(guild_id,user_id,role_id) VALUES(?,?,?)", key).lastrowid


def get_role_request(request_id):
    with _db() as con:
        row = con.execute("SELECT * FROM cc_role_requests WHERE id=?", (request_id,)).fetchone()
    return dict(row) if row else None


def decide_role_request(request_id, status, staff_id):
    with _db() as con:
        return con.execute("UPDATE cc_role_requests SET status=?, decided_by=? WHERE id=? AND status='MENUNGGU'",
                           (status, str(staff_id), request_id)).rowcount == 1


def reopen_role_request(request_id):
    with _db() as con:
        con.execute("UPDATE cc_role_requests SET status='MENUNGGU', decided_by='' WHERE id=?", (request_id,))


def drop_role_request(request_id):
    with _db() as con:
        con.execute("DELETE FROM cc_role_requests WHERE id=?", (request_id,))


def publish_channels(channels, guild_id=""):
    """Dipakai Pak Camat: daftar channel yang bisa ia kirimi embed."""
    with _db(timeout=2) as con:
        if guild_id:
            con.execute("INSERT OR REPLACE INTO cc_meta(key,value) VALUES('guild_id',?)", (str(guild_id),))
        con.execute("DELETE FROM cc_channels")
        con.executemany("INSERT INTO cc_channels(id,name,category,position) VALUES(?,?,?,?)",
                        [(c["id"], c["name"], c["category"], i) for i, c in enumerate(channels)])


def claim_embed_job():
    with _db(timeout=2) as con:
        con.execute("""UPDATE cc_embed_jobs SET status='BATAL', media=NULL, result='Pak Camat tidak aktif saat diminta.'
                       WHERE status='MENUNGGU' AND created_at < datetime('now','-10 minutes')""")
        row = con.execute("SELECT * FROM cc_embed_jobs WHERE status='MENUNGGU' ORDER BY id LIMIT 1").fetchone()
        if not row or con.execute("UPDATE cc_embed_jobs SET status='DIPROSES' WHERE id=? AND status='MENUNGGU'",
                                  (row["id"],)).rowcount != 1:
            return None
    return {"id": row["id"], "data": json.loads(row["data"]), "media": row["media"]}


def finish_embed_job(job_id, result, ok=True):
    with _db() as con:
        # Gambar tidak disimpan setelah terkirim supaya database tidak membengkak.
        con.execute("UPDATE cc_embed_jobs SET status=?, result=?, media=NULL WHERE id=?",
                    ("SELESAI" if ok else "GAGAL", result[:500], job_id))
        row = con.execute("SELECT data FROM cc_embed_jobs WHERE id=?", (job_id,)).fetchone()
        editing = json.loads(row["data"]).get("action") == "edit"
        # Masuk ke log, menu notifikasi, dan halaman notifikasi.
        level = "error" if not ok else "warning" if "Tidak dikenali" in result or "gagal" in result else "info"
        event = (level, "bot", "Edit pesan" if editing else "Kirim pesan",
                 ("PESAN_DIEDIT" if editing else "PESAN_TERKIRIM") if ok else "PESAN_GAGAL",
                 result[:500].replace("\n", " "), "")
        for table in ("cc_diagnostic_logs", "cc_notifications"):
            con.execute(f"INSERT INTO {table}(level,source,operation,code,message,endpoint) VALUES(?,?,?,?,?,?)",
                        event)


@app.post("/api/v1/diagnostics")
def diagnostics_create():
    access = _diagnostic_access()
    if not access:
        return _json_error("Akses log diagnostik ditolak.", 403)
    body = request.get_json(silent=True) or {}
    source = str(body.get("source", "client"))[:24]
    operation = str(body.get("operation", "unknown"))[:64]
    code = str(body.get("code", "CLIENT_ERROR"))[:64]
    message = str(body.get("message", "Terjadi kesalahan."))[:500]
    endpoint = str(body.get("endpoint", "")).split("?", 1)[0][:200]
    level = str(body.get("level", "error"))[:12]
    scope = "setup" if access == "Setup" else str(body.get("scope", "system"))[:16]
    if access == "Setup" and (source != "client" or not any(
        word in operation.lower() for word in ("connection", "setup", "bootstrap", "health")
    )):
        return _json_error("Sesi Setup hanya boleh mengirim diagnostik koneksi dan konfigurasi awal.", 403)
    _record_diagnostic(level, source, operation, code, message, endpoint, scope)
    return jsonify({"ok": True})


@app.post("/api/v1/setup/bootstrap")
def setup_bootstrap():
    if not SETUP_PIN:
        return _json_error("CONTROL_CENTER_SETUP_PIN belum diatur di environment server.", 503)
    body = request.get_json(silent=True) or {}
    if not hmac.compare_digest(str(body.get("setup_pin", "")), SETUP_PIN):
        _record_diagnostic("warning", "auth", "bootstrap", "SETUP_PIN_INVALID",
                           "PIN Setup tidak valid.", "/api/v1/setup/bootstrap", "setup")
        return _json_error("PIN Setup tidak valid.", 401)
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    display_name = str(body.get("display_name", username)).strip() or username
    if len(username) < 3 or len(username) > 32:
        return _json_error("Username harus 3–32 karakter.", 400)
    if len(password) < 8 or len(password) > 128:
        return _json_error("Password harus 8–128 karakter.", 400)
    if len(display_name) > 60:
        return _json_error("Nama pengguna maksimal 60 karakter.", 400)
    with _db() as con:
        con.execute("BEGIN IMMEDIATE")
        exists = con.execute("SELECT 1 FROM cc_accounts WHERE role='Owner' LIMIT 1").fetchone()
        if exists:
            con.execute("""
                INSERT INTO cc_diagnostic_logs(level,source,operation,code,message,endpoint,scope)
                VALUES('warning','backend','bootstrap','OWNER_ALREADY_EXISTS',
                       'Bootstrap ditolak karena Owner pertama sudah dibuat.',
                       '/api/v1/setup/bootstrap','setup')
            """)
            return _json_error("Owner pertama sudah dibuat. Gunakan login Owner.", 409)
        account_id = str(uuid.uuid4())
        password_hash, password_salt = _hash_password(password)
        try:
            con.execute("""
                INSERT INTO cc_accounts(account_id,public_user_id,username,display_name,role,password_hash,password_salt)
                VALUES(?,?,?,?,'Owner',?,?)
            """, (account_id, OWNER_PUBLIC_USER_ID, username, display_name, password_hash, password_salt))
        except sqlite3.IntegrityError:
            return _json_error("Username sudah digunakan.", 409)
    token = _issue_session(account_id)
    return jsonify({"ok": True, "message": "Owner pertama berhasil dibuat.", "token": token,
                    "account": {"id": account_id, "user_id": OWNER_PUBLIC_USER_ID, "username": username, "display_name": display_name, "role": "Owner", "active": True}}), 201


@app.post("/api/v1/auth/login")
def login():
    body = request.get_json(silent=True) or {}
    identifier = str(body.get("username", body.get("identifier", ""))).strip()
    password = str(body.get("password", ""))
    with _db() as con:
        # Prefer an exact login username. Otherwise accept a unique display name.
        row = con.execute(
            "SELECT * FROM cc_accounts WHERE username=? COLLATE NOCASE",
            (identifier,)
        ).fetchone()
        if row is None:
            matches = con.execute(
                "SELECT * FROM cc_accounts WHERE display_name=? COLLATE NOCASE ORDER BY created_at,account_id LIMIT 2",
                (identifier,)
            ).fetchall()
            row = matches[0] if len(matches) == 1 else None
    if not row or not row["active"] or not _verify_password(password, row["password_hash"], row["password_salt"]):
        return _json_error("Username atau password salah, atau akun tidak aktif.", 401)
    token = _issue_session(row["account_id"])
    return jsonify({"ok": True, "token": token, "account": {
        "id": row["account_id"], "user_id": row["public_user_id"], "username": row["username"], "display_name": row["display_name"],
        "profile_photo": row["profile_photo"], "role": row["role"], "active": True,
        "created_at": row["created_at"]
    }})


@app.post("/api/v1/auth/logout")
@require_roles("Owner", "Pengurus", "Developer")
def logout():
    token = request.headers.get("Authorization", "")[7:].strip()
    with _db() as con:
        con.execute("DELETE FROM cc_sessions WHERE token_hash=?", (hashlib.sha256(token.encode()).hexdigest(),))
    return jsonify({"ok": True})


@app.get("/api/v1/auth/me")
@require_roles("Owner", "Pengurus", "Developer")
def me():
    a = g.account
    return jsonify({"ok": True, "account": {"id": a["account_id"], "user_id": a["public_user_id"], "username": a["username"], "display_name": a["display_name"],
                    "profile_photo": a["profile_photo"], "role": a["role"], "active": bool(a["active"]),
                    "created_at": a["created_at"]}})


@app.patch("/api/v1/auth/profile")
@require_roles("Owner", "Pengurus", "Developer")
def update_profile():
    body = request.get_json(silent=True) or {}
    allowed = {"display_name", "profile_photo", "current_password", "new_password"}
    if not body or set(body) - allowed:
        return _json_error("Data perubahan profil tidak valid.", 400)

    display_name = body.get("display_name")
    photo = body.get("profile_photo")
    current_password = str(body.get("current_password", ""))
    new_password = str(body.get("new_password", ""))

    if display_name is not None:
        display_name = str(display_name).strip()
        if not display_name or len(display_name) > 60:
            return _json_error("Nama tampilan wajib diisi dan maksimal 60 karakter.", 400)
    if photo is not None:
        if not isinstance(photo, str) or len(photo) > 700_000:
            return _json_error("Foto profil terlalu besar atau tidak valid (maksimal sekitar 500 KB).", 400)
        try:
            photo_bytes = base64.b64decode(photo, validate=True)
        except (ValueError, TypeError):
            return _json_error("Data foto profil tidak valid.", 400)
        if len(photo_bytes) > 512_000 or not photo_bytes.startswith(b"\xff\xd8\xff"):
            return _json_error("Foto profil harus berupa JPEG maksimal 500 KB.", 400)
    if bool(current_password) != bool(new_password):
        return _json_error("Isi password lama dan password baru untuk mengubah password.", 400)
    if new_password and not 8 <= len(new_password) <= 128:
        return _json_error("Password baru harus 8–128 karakter.", 400)

    token = request.headers.get("Authorization", "")[7:].strip()
    with _db() as con:
        row = con.execute(
            "SELECT account_id,password_hash,password_salt FROM cc_accounts WHERE account_id=?",
            (g.account["account_id"],)
        ).fetchone()
        if new_password and not _verify_password(current_password, row["password_hash"], row["password_salt"]):
            return _json_error("Password lama tidak sesuai.", 401)

        updates = []
        values = []
        if display_name is not None:
            updates.append("display_name=?")
            values.append(display_name)
        if photo is not None:
            updates.append("profile_photo=?")
            values.append(photo)
        if new_password:
            password_hash, password_salt = _hash_password(new_password)
            updates.extend(["password_hash=?", "password_salt=?"])
            values.extend([password_hash, password_salt])
        if updates:
            values.append(g.account["account_id"])
            try:
                con.execute(
                    f"UPDATE cc_accounts SET {', '.join(updates)}, updated_at=CURRENT_TIMESTAMP WHERE account_id=?",
                    values
                )
            except sqlite3.IntegrityError:
                return _json_error("Username sudah digunakan akun lain.", 409)
        if new_password:
            con.execute(
                "DELETE FROM cc_sessions WHERE account_id=? AND token_hash<>?",
                (g.account["account_id"], hashlib.sha256(token.encode()).hexdigest())
            )
        updated = con.execute(
            "SELECT account_id,username,display_name,profile_photo,role,active FROM cc_accounts WHERE account_id=?",
            (g.account["account_id"],)
        ).fetchone()
    return jsonify({"ok": True, "account": {
        "id": updated["account_id"], "username": updated["username"],
        "display_name": updated["display_name"], "profile_photo": updated["profile_photo"],
        "role": updated["role"], "active": bool(updated["active"]),
        "user_id": g.account["public_user_id"]
    }})


@app.get("/api/v1/accounts")
@require_roles("Owner")
def list_accounts():
    with _db() as con:
        rows = con.execute("""
            SELECT account_id,public_user_id,username,display_name,role,active,created_at,updated_at
            FROM cc_accounts ORDER BY created_at,username
        """).fetchall()
    return jsonify({"ok": True, "accounts": [
        {"id": r["account_id"], "user_id": r["public_user_id"], "username": r["username"], "display_name": r["display_name"], "role": r["role"],
         "active": bool(r["active"]), "created_at": r["created_at"], "updated_at": r["updated_at"]}
        for r in rows
    ]})


@app.post("/api/v1/accounts")
@require_roles("Owner")
def create_account():
    body = request.get_json(silent=True) or {}
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    role = str(body.get("role", ""))
    display_name = str(body.get("display_name", username)).strip() or username
    if len(username) < 3 or len(username) > 32:
        return _json_error("Username harus 3–32 karakter.", 400)
    if len(password) < 8 or len(password) > 128:
        return _json_error("Password harus 8–128 karakter.", 400)
    if role not in {"Owner", "Pengurus", "Developer"}:
        return _json_error("Role tidak valid.", 400)
    if len(display_name) > 60:
        return _json_error("Nama pengguna maksimal 60 karakter.", 400)
    account_id = str(uuid.uuid4())
    password_hash, password_salt = _hash_password(password)
    with _db() as con:
        try:
            public_user_id = _new_public_user_id(con)
            con.execute("""
                INSERT INTO cc_accounts(account_id,public_user_id,username,display_name,role,password_hash,password_salt)
                VALUES(?,?,?,?,?,?,?)
            """, (account_id, public_user_id, username, display_name, role, password_hash, password_salt))
        except sqlite3.IntegrityError:
            return _json_error("Username sudah digunakan.", 409)
    return jsonify({"ok": True, "account": {
        "id": account_id, "user_id": public_user_id, "username": username, "display_name": display_name, "role": role, "active": True
    }}), 201


@app.patch("/api/v1/accounts/<account_id>")
@require_roles("Owner")
def update_account(account_id):
    body = request.get_json(silent=True) or {}
    if set(body) != {"active"} or not isinstance(body["active"], bool):
        return _json_error("Permintaan hanya boleh berisi status active true/false.", 400)
    with _db() as con:
        target = con.execute("SELECT account_id,role,active FROM cc_accounts WHERE account_id=?", (account_id,)).fetchone()
        if not target:
            return _json_error("Akun tidak ditemukan.", 404)
        if target["role"] == "Owner" and not body["active"] and target["active"]:
            active_owners = con.execute("SELECT COUNT(*) FROM cc_accounts WHERE role='Owner' AND active=1").fetchone()[0]
            if active_owners <= 1:
                return _json_error("Owner aktif terakhir tidak boleh dinonaktifkan.", 409)
        con.execute("UPDATE cc_accounts SET active=?,updated_at=CURRENT_TIMESTAMP WHERE account_id=?",
                    (int(body["active"]), account_id))
        if not body["active"]:
            con.execute("DELETE FROM cc_sessions WHERE account_id=?", (account_id,))
    return jsonify({"ok": True})


@app.delete("/api/v1/accounts/<account_id>")
@require_roles("Owner")
def delete_account(account_id):
    with _db() as con:
        target = con.execute("SELECT account_id,role,active FROM cc_accounts WHERE account_id=?", (account_id,)).fetchone()
        if not target:
            return _json_error("Akun tidak ditemukan.", 404)
        if target["role"] == "Owner" and target["active"]:
            active_owners = con.execute("SELECT COUNT(*) FROM cc_accounts WHERE role='Owner' AND active=1").fetchone()[0]
            if active_owners <= 1:
                return _json_error("Owner aktif terakhir tidak boleh dihapus.", 409)
        con.execute("DELETE FROM cc_accounts WHERE account_id=?", (account_id,))
    return jsonify({"ok": True})


def start_control_center_api():
    global _started
    with _start_lock:
        if _started:
            return
        _init_db()
        port = int(os.getenv("PORT", os.getenv("CONTROL_CENTER_API_PORT", "8080")))
        thread = threading.Thread(
            target=lambda: app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False, threaded=True),
            name="control-center-api", daemon=True
        )
        thread.start()
        _started = True
        app.logger.info("Control Center API started on port %s", port)
