"""Transactional SQLite storage and one-time migration for Pak Polisi state."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any


def _validate_violations(value: Any) -> None:
    if not isinstance(value, dict):
        raise ValueError("violations.json must contain an object")
    for user_id, entries in value.items():
        if not str(user_id).isdigit() or not isinstance(entries, list):
            raise ValueError("Invalid violations user entry")
        for item in entries:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("reason"), str)
                or not isinstance(item.get("points"), int)
                or isinstance(item.get("points"), bool)
                or not isinstance(item.get("timestamp"), (int, float))
            ):
                raise ValueError("Invalid violation record")


def _validate_pending(value: Any) -> None:
    if not isinstance(value, list):
        raise ValueError("pending_punishments.json must contain a list")
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Invalid pending punishment")
        required = ("guild_id", "user_id", "action", "expires_at")
        if any(key not in item for key in required):
            raise ValueError("Pending punishment is missing required fields")
        if (
            not isinstance(item["guild_id"], int)
            or not isinstance(item["user_id"], int)
            or item["action"] not in {"unban", "unjail"}
            or not isinstance(item["expires_at"], (int, float))
        ):
            raise ValueError("Invalid pending punishment fields")
        if item["action"] == "unjail" and not isinstance(item.get("role_id"), int):
            raise ValueError("Unjail punishment is missing role_id")


@contextmanager
def _connect(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        with conn:
            yield conn
    finally:
        if os.name == "posix":
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(path) + suffix)
                if candidate.exists():
                    os.chmod(candidate, 0o600)
        conn.close()


def load_state(
    database: Path, violations_file: Path, pending_file: Path
) -> tuple[dict, list]:
    """Load SQLite state; import legacy JSON once only when SQLite is empty."""
    with _connect(database) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS police_state "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS police_meta "
            "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        migrated = conn.execute(
            "SELECT value FROM police_meta WHERE key='legacy_json_migrated'"
        ).fetchone()

        if migrated is None:
            existing_state = conn.execute(
                "SELECT 1 FROM police_state LIMIT 1"
            ).fetchone()
            if (
                existing_state is None
                and not violations_file.is_file()
                and not pending_file.is_file()
            ):
                # Keep migration open until a legacy source is available.
                return {}, []

            if existing_state is None:
                violations = (
                    json.loads(violations_file.read_text(encoding="utf-8"))
                    if violations_file.is_file() else {}
                )
                pending = (
                    json.loads(pending_file.read_text(encoding="utf-8"))
                    if pending_file.is_file() else []
                )
                _validate_violations(violations)
                _validate_pending(pending)
                conn.execute(
                    "INSERT INTO police_state(key, value) VALUES(?, ?)",
                    ("violations", json.dumps(violations, ensure_ascii=False)),
                )
                conn.execute(
                    "INSERT INTO police_state(key, value) VALUES(?, ?)",
                    ("pending", json.dumps(pending, ensure_ascii=False)),
                )

            # Existing SQLite rows are authoritative; never replace them with
            # legacy JSON merely because an older DB lacks the migration marker.
            conn.execute(
                "INSERT INTO police_meta(key, value) VALUES(?, ?)",
                ("legacy_json_migrated", "1"),
            )

        rows = dict(conn.execute("SELECT key, value FROM police_state"))
        violations = json.loads(rows.get("violations", "{}"))
        pending = json.loads(rows.get("pending", "[]"))
        _validate_violations(violations)
        _validate_pending(pending)
        return violations, pending


def _save(database: Path, key: str, value: Any) -> None:
    serialized = json.dumps(value, ensure_ascii=False)
    with _connect(database) as conn:
        conn.execute(
            "INSERT INTO police_state(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, serialized),
        )


def save_violations(database: Path, value: dict) -> None:
    _validate_violations(value)
    _save(database, "violations", value)


def save_pending(database: Path, value: list) -> None:
    _validate_pending(value)
    _save(database, "pending", value)
