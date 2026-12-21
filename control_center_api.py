from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from flask import Flask, g, jsonify, request

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("CONTROL_CENTER_DB_PATH", str(ROOT / "data" / "control_center.sqlite3")))
if not DB_PATH.is_absolute():
    DB_PATH = ROOT / DB_PATH
SETUP_PIN = os.getenv("CONTROL_CENTER_SETUP_PIN", "").strip()
TOKEN_TTL = max(300, int(os.getenv("CONTROL_CENTER_TOKEN_TTL", "43200")))
app = Flask("kota_kita_control_center")
_started = False
_start_lock = threading.Lock()


@contextmanager
def _db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    try:
        with con:
            yield con
    finally:
        con.close()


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
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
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
        con.execute("CREATE INDEX IF NOT EXISTS idx_cc_sessions_account ON cc_sessions(account_id)")


def _json_error(message: str, status: int):
    return jsonify({"ok": False, "error": message}), status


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
            SELECT a.account_id,a.username,a.role,a.active,s.expires_at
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
    except Exception:
        app.logger.exception("Control Center health check failed")
        return _json_error("Backend aktif, tetapi database Control Center tidak dapat diakses.", 503)


@app.get("/api/v1/setup/status")
def setup_status():
    with _db() as con:
        count = con.execute("SELECT COUNT(*) FROM cc_accounts WHERE role='Owner'").fetchone()[0]
    return jsonify({"ok": True, "owner_exists": count > 0, "setup_available": count == 0 and bool(SETUP_PIN)})


@app.post("/api/v1/setup/bootstrap")
def setup_bootstrap():
    if not SETUP_PIN:
        return _json_error("CONTROL_CENTER_SETUP_PIN belum diatur di environment server.", 503)
    body = request.get_json(silent=True) or {}
    if not hmac.compare_digest(str(body.get("setup_pin", "")), SETUP_PIN):
        return _json_error("PIN Setup tidak valid.", 401)
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    if len(username) < 3 or len(username) > 32:
        return _json_error("Username harus 3–32 karakter.", 400)
    if len(password) < 8 or len(password) > 128:
        return _json_error("Password harus 8–128 karakter.", 400)
    with _db() as con:
        con.execute("BEGIN IMMEDIATE")
        exists = con.execute("SELECT 1 FROM cc_accounts WHERE role='Owner' LIMIT 1").fetchone()
        if exists:
            return _json_error("Owner pertama sudah dibuat. Gunakan login Owner.", 409)
        account_id = str(uuid.uuid4())
        password_hash, password_salt = _hash_password(password)
        try:
            con.execute("""
                INSERT INTO cc_accounts(account_id,username,role,password_hash,password_salt)
                VALUES(?,?,'Owner',?,?)
            """, (account_id, username, password_hash, password_salt))
        except sqlite3.IntegrityError:
            return _json_error("Username sudah digunakan.", 409)
    token = _issue_session(account_id)
    return jsonify({"ok": True, "message": "Owner pertama berhasil dibuat.", "token": token,
                    "account": {"id": account_id, "username": username, "role": "Owner", "active": True}}), 201


@app.post("/api/v1/auth/login")
def login():
    body = request.get_json(silent=True) or {}
    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    with _db() as con:
        row = con.execute("SELECT * FROM cc_accounts WHERE username=? COLLATE NOCASE", (username,)).fetchone()
    if not row or not row["active"] or not _verify_password(password, row["password_hash"], row["password_salt"]):
        return _json_error("Username atau password salah, atau akun tidak aktif.", 401)
    token = _issue_session(row["account_id"])
    return jsonify({"ok": True, "token": token, "account": {
        "id": row["account_id"], "username": row["username"], "role": row["role"], "active": True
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
    return jsonify({"ok": True, "account": {"id": a["account_id"], "username": a["username"],
                    "role": a["role"], "active": bool(a["active"])}})


@app.get("/api/v1/accounts")
@require_roles("Owner")
def list_accounts():
    with _db() as con:
        rows = con.execute("""
            SELECT account_id,username,role,active,created_at,updated_at
            FROM cc_accounts ORDER BY created_at,username
        """).fetchall()
    return jsonify({"ok": True, "accounts": [
        {"id": r["account_id"], "username": r["username"], "role": r["role"],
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
    if len(username) < 3 or len(username) > 32:
        return _json_error("Username harus 3–32 karakter.", 400)
    if len(password) < 8 or len(password) > 128:
        return _json_error("Password harus 8–128 karakter.", 400)
    if role not in {"Owner", "Pengurus", "Developer"}:
        return _json_error("Role tidak valid.", 400)
    account_id = str(uuid.uuid4())
    password_hash, password_salt = _hash_password(password)
    with _db() as con:
        try:
            con.execute("""
                INSERT INTO cc_accounts(account_id,username,role,password_hash,password_salt)
                VALUES(?,?,?,?,?)
            """, (account_id, username, role, password_hash, password_salt))
        except sqlite3.IntegrityError:
            return _json_error("Username sudah digunakan.", 409)
    return jsonify({"ok": True, "account": {
        "id": account_id, "username": username, "role": role, "active": True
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
