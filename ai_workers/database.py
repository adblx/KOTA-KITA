
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any

STATUSES = {
    "PENDING", "APPROVED", "REJECTED",
    "RUNNING", "COMPLETED", "FAILED", "EXPIRED"
}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or utc_now()).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self):
        con = sqlite3.connect(self.path, timeout=15)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA busy_timeout = 15000")
        con.execute("PRAGMA foreign_keys = ON")
        try:
            with con:
                yield con
        finally:
            if os.name == "posix":
                for suffix in ("", "-wal", "-shm"):
                    path = Path(str(self.path) + suffix)
                    if path.exists():
                        os.chmod(path, 0o600)
            con.close()

    def _init_schema(self) -> None:
        with self.connect() as con:
            con.execute("PRAGMA journal_mode = WAL")
            con.execute("PRAGMA synchronous = NORMAL")
            con.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                worker TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN (
                    'PENDING','APPROVED','REJECTED',
                    'RUNNING','COMPLETED','FAILED','EXPIRED'
                )),
                needs_approval INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                result TEXT,
                parent_task_id TEXT REFERENCES tasks(task_id)
            );

            CREATE TABLE IF NOT EXISTS approvals (
                approval_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL REFERENCES tasks(task_id),
                status TEXT NOT NULL CHECK(status IN (
                    'PENDING','APPROVED','REJECTED','EXPIRED'
                )),
                requested_by TEXT NOT NULL,
                decided_by TEXT,
                reason TEXT,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                decided_at TEXT,
                version INTEGER NOT NULL DEFAULT 1
            );

            CREATE INDEX IF NOT EXISTS idx_approvals_status
                ON approvals(status, expires_at);

            CREATE TABLE IF NOT EXISTS audit_log (
                audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                actor_id TEXT NOT NULL,
                action TEXT NOT NULL,
                task_id TEXT,
                approval_id TEXT,
                details_json TEXT NOT NULL DEFAULT '{}'
            );

            CREATE TABLE IF NOT EXISTS worker_memory (
                memory_id INTEGER PRIMARY KEY AUTOINCREMENT,
                worker TEXT NOT NULL,
                memory_key TEXT NOT NULL,
                memory_value TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(worker, memory_key)
            );

            CREATE TABLE IF NOT EXISTS task_handoffs (
              source_task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
              marketing_task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id),
              created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS marketing_publications (
                action_key TEXT PRIMARY KEY,
                task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id),
                status TEXT NOT NULL CHECK(status IN ('RESERVED','PUBLISHED','FAILED')),
                channel_id TEXT,
                message_id TEXT,
                message_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS marketing_publication_incidents (
                task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
                action_key TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('OPEN','RESOLVED')),
                decision TEXT,
                decided_by TEXT,
                decided_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS manager_report_processing (
                guild_id TEXT NOT NULL,
                report_id INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('RUNNING','COMPLETED','FAILED')),
                attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, report_id)
            );

            CREATE INDEX IF NOT EXISTS idx_manager_report_processing_status
                ON manager_report_processing(status, updated_at);

            CREATE TABLE IF NOT EXISTS role_creation_jobs (
                approval_id TEXT PRIMARY KEY REFERENCES approvals(approval_id),
                task_id TEXT NOT NULL UNIQUE REFERENCES tasks(task_id),
                guild_id TEXT NOT NULL,
                role_name TEXT NOT NULL,
                purpose TEXT NOT NULL,
                permissions_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('PENDING','CREATING','COMPLETED','FAILED')),
                role_id TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_role_creation_jobs_status
                ON role_creation_jobs(status, created_at);
            """)

    def audit(
        self,
        actor_id: str,
        action: str,
        task_id: str | None = None,
        approval_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self.connect() as con:
            con.execute(
                """
                INSERT INTO audit_log
                    (at, actor_id, action, task_id, approval_id, details_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    iso(),
                    actor_id,
                    action,
                    task_id,
                    approval_id,
                    json.dumps(details or {}, ensure_ascii=False),
                ),
            )

    def bootstrap_manager_report_history(self, guild_id: str | int) -> None:
        """On first enablement, skip stale history but leave the newest report eligible."""
        guild_key = str(guild_id)
        now_text = iso()
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                """
                SELECT 1 FROM manager_report_processing
                WHERE guild_id = ? LIMIT 1
                """,
                (guild_key,),
            ).fetchone()
            if existing is not None:
                return

            latest = con.execute(
                """
                SELECT MAX(report_id) AS latest_report_id
                FROM marketing_reports
                WHERE guild_id = ?
                """,
                (guild_key,),
            ).fetchone()
            latest_id = latest["latest_report_id"] if latest else None
            if latest_id is None:
                return

            con.execute(
                """
                INSERT OR IGNORE INTO manager_report_processing (
                    guild_id, report_id, status, attempts,
                    last_error, started_at, updated_at
                )
                SELECT guild_id, report_id, 'COMPLETED', 0,
                       'Historical report skipped during initial Manager setup',
                       ?, ?
                FROM marketing_reports
                WHERE guild_id = ? AND report_id < ?
                """,
                (now_text, now_text, guild_key, int(latest_id)),
            )

    def claim_manager_report(
        self,
        guild_id: str | int,
        report_id: int,
        *,
        stale_after_seconds: int = 600,
        retry_after_seconds: int = 300,
    ) -> bool:
        """Claim a finalized Marketing report for automatic Manager analysis."""
        now = utc_now()
        now_text = iso(now)
        stale_before = iso(now - timedelta(seconds=max(60, stale_after_seconds)))
        retry_before = iso(now - timedelta(seconds=max(30, retry_after_seconds)))
        guild_key = str(guild_id)

        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                """
                SELECT status, updated_at
                FROM manager_report_processing
                WHERE guild_id = ? AND report_id = ?
                """,
                (guild_key, int(report_id)),
            ).fetchone()

            if row is not None:
                status = str(row["status"])
                updated_at = str(row["updated_at"])
                if status == "COMPLETED":
                    return False
                if status == "RUNNING" and updated_at >= stale_before:
                    return False
                if status == "FAILED" and updated_at >= retry_before:
                    return False

                con.execute(
                    """
                    UPDATE manager_report_processing
                    SET status = 'RUNNING',
                        attempts = attempts + 1,
                        last_error = NULL,
                        started_at = ?,
                        updated_at = ?
                    WHERE guild_id = ? AND report_id = ?
                    """,
                    (now_text, now_text, guild_key, int(report_id)),
                )
            else:
                con.execute(
                    """
                    INSERT INTO manager_report_processing (
                        guild_id, report_id, status, attempts,
                        last_error, started_at, updated_at
                    ) VALUES (?, ?, 'RUNNING', 1, NULL, ?, ?)
                    """,
                    (guild_key, int(report_id), now_text, now_text),
                )
        return True

    def finish_manager_report(
        self,
        guild_id: str | int,
        report_id: int,
        *,
        success: bool,
        error: str | None = None,
    ) -> None:
        status = "COMPLETED" if success else "FAILED"
        now_text = iso()
        clean_error = str(error or "").strip()[:1000] or None
        with self.connect() as con:
            con.execute(
                """
                UPDATE manager_report_processing
                SET status = ?, last_error = ?, updated_at = ?
                WHERE guild_id = ? AND report_id = ?
                """,
                (status, clean_error, now_text, str(guild_id), int(report_id)),
            )
            con.execute(
                """
                INSERT INTO audit_log (
                    at, actor_id, action, task_id, approval_id, details_json
                ) VALUES (?, 'system', ?, NULL, NULL, ?)
                """,
                (
                    now_text,
                    "MANAGER_REPORT_" + status,
                    json.dumps(
                        {
                            "guild_id": str(guild_id),
                            "report_id": int(report_id),
                            "error": clean_error,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )

    def create_approval_task(
        self,
        *,
        title: str,
        description: str,
        worker: str,
        requested_by: str,
        ttl_hours: int,
        parent_task_id: str | None = None,
    ) -> tuple[str, str]:
        task_id = uuid.uuid4().hex
        approval_id = uuid.uuid4().hex
        now = utc_now()

        with self.connect() as con:
            con.execute(
                """
                INSERT INTO tasks (
                    task_id, title, description, worker, status,
                    needs_approval, created_at, updated_at, parent_task_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id, title, description, worker, "PENDING",
                    1, iso(now), iso(now), parent_task_id,
                ),
            )

            con.execute(
                """
                INSERT INTO approvals (
                    approval_id, task_id, status, requested_by,
                    created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    approval_id, task_id, "PENDING", requested_by,
                    iso(now), iso(now + timedelta(hours=ttl_hours)),
                ),
            )

            con.execute(
                """
                INSERT INTO audit_log
                    (at, actor_id, action, task_id, approval_id, details_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    iso(now), requested_by, "APPROVAL_REQUESTED",
                    task_id, approval_id, "{}",
                ),
            )

        return task_id, approval_id

    def get_approval(self, approval_id: str) -> sqlite3.Row | None:
        with self.connect() as con:
            return con.execute(
                """
                SELECT a.*, t.title, t.description, t.worker,
                       t.status AS task_status
                FROM approvals a
                JOIN tasks t USING(task_id)
                WHERE approval_id = ?
                """,
                (approval_id,),
            ).fetchone()

    def decide_approval(
        self,
        approval_id: str,
        *,
        owner_id: int,
        actor_id: int,
        decision: str,
        reason: str | None = None,
        audit_action: str | None = None,
    ) -> tuple[bool, str]:

        if decision not in {"APPROVED", "REJECTED"}:
            return False, "Keputusan tidak valid."

        now = utc_now()
        message = "Persetujuan dicatat."

        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")

            row = con.execute(
                """
                SELECT
                    a.*,
                    t.worker,
                    t.title,
                    t.description
                FROM approvals a
                JOIN tasks t ON t.task_id = a.task_id
                WHERE a.approval_id = ?
                """,
                (approval_id,),
            ).fetchone()

            # Validasi Owner
            if actor_id != owner_id:
                return False, (
                    "Hanya Owner yang dapat memutuskan "
                    "pengajuan ini."
                )

            # Validasi pengajuan
            if row is None:
                return False, "Pengajuan tidak ditemukan."

            if row["status"] != "PENDING":
                return False, (
                    f"Pengajuan sudah diproses "
                    f"(status: {row['status']})."
                )

            # Pastikan task induk juga masih PENDING sebelum approval diubah.
            # Tanpa pemeriksaan ini, return setelah UPDATE approval dapat membuat
            # approval=APPROVED sementara task tetap FAILED/REJECTED (split-brain).
            task_state = con.execute(
                "SELECT status FROM tasks WHERE task_id = ?",
                (row["task_id"],),
            ).fetchone()
            if task_state is None or task_state["status"] != "PENDING":
                return False, "Status tugas sudah berubah. Approval tidak diubah."

            # Validasi kedaluwarsa
            if datetime.fromisoformat(row["expires_at"]) <= now:
                con.execute(
                    """
                    UPDATE approvals
                    SET status = 'EXPIRED',
                        decided_at = ?
                    WHERE approval_id = ?
                    AND status = 'PENDING'
                    """,
                    (iso(now), approval_id),
                )

                con.execute(
                    """
                    UPDATE tasks
                    SET status = 'EXPIRED',
                        updated_at = ?
                    WHERE task_id = ?
                    AND status = 'PENDING'
                    """,
                    (iso(now), row["task_id"]),
                )

                con.execute(
                    """
                    INSERT INTO audit_log (
                        at, actor_id, action,
                        task_id, approval_id, details_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        iso(now),
                        str(actor_id),
                        "APPROVAL_EXPIRED",
                        row["task_id"],
                        approval_id,
                        "{}",
                    ),
                )

                return False, (
                    "Pengajuan sudah kedaluwarsa. "
                    "Worker harus mengajukan ulang."
                )

            # Validasi alasan penolakan
            if decision == "REJECTED" and not (
                reason and reason.strip()
            ):
                return False, "Alasan penolakan wajib diisi."

            clean_reason = reason.strip() if reason else None

            # Proposal Manager -> Marketing hanya boleh di-handoff jika
            # proposal induk memang memiliki izin publikasi yang eksplisit.
            if (
                decision == "APPROVED"
                and row["worker"] == "AI Manager Proposal"
                and "PUBLISH_COMMUNITY_CONTENT" not in str(row["description"] or "")
            ):
                return False, (
                    "Handoff dibatalkan: proposal Manager tidak memiliki "
                    "penanda izin PUBLISH_COMMUNITY_CONTENT. Tidak ada tugas Marketing dibuat."
                )

            # Update approval
            updated_approval = con.execute(
                """
                UPDATE approvals
                SET status = ?,
                    decided_by = ?,
                    reason = ?,
                    decided_at = ?
                WHERE approval_id = ?
                AND status = 'PENDING'
                """,
                (
                    decision,
                    str(actor_id),
                    clean_reason,
                    iso(now),
                    approval_id,
                ),
            )

            if updated_approval.rowcount != 1:
                return False, "Pengajuan sudah diproses oleh pihak lain."

            # Update status task asal
            task_status = (
                "APPROVED"
                if decision == "APPROVED"
                else "REJECTED"
            )

            updated_task = con.execute(
                """
                UPDATE tasks
                SET status = ?,
                    updated_at = ?
                WHERE task_id = ?
                AND status = 'PENDING'
                """,
                (
                    task_status,
                    iso(now),
                    row["task_id"],
                ),
            )

            if updated_task.rowcount != 1:
                # UPDATE approval sudah terjadi dalam transaksi ini; rollback
                # agar tidak ada keputusan parsial yang tersimpan.
                con.rollback()
                return False, "Status tugas berubah. Seluruh perubahan approval dibatalkan."

            # Catat keputusan Owner
            con.execute(
                """
                INSERT INTO audit_log (
                    at, actor_id, action,
                    task_id, approval_id, details_json
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    iso(now),
                    str(actor_id),
                    f"APPROVAL_{decision}",
                    row["task_id"],
                    approval_id,
                    json.dumps(
                        {"reason": clean_reason},
                        ensure_ascii=False,
                    ),
                ),
            )

            # Audit khusus untuk keputusan yang memiliki konsekuensi alur tambahan.
            # Disimpan dalam transaksi yang sama dengan keputusan approval.
            if audit_action:
                con.execute(
                    """
                    INSERT INTO audit_log (
                        at, actor_id, action,
                        task_id, approval_id, details_json
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        iso(now),
                        str(actor_id),
                        audit_action,
                        row["task_id"],
                        approval_id,
                        json.dumps(
                            {"reason": clean_reason},
                            ensure_ascii=False,
                        ),
                    ),
                )

            # HANDOFF OTOMATIS MANAGER → MARKETING
            if (
                decision == "APPROVED"
                and row["worker"] == "AI Manager Proposal"
            ):
                existing = con.execute(
                    """
                    SELECT marketing_task_id
                    FROM task_handoffs
                    WHERE source_task_id = ?
                    """,
                    (row["task_id"],),
                ).fetchone()

                if existing is None:
                    marketing_task_id = uuid.uuid4().hex
                    handoff_title = row["title"]
                    handoff_description = row["description"]
                    selected_choice = clean_reason

                    if row["worker"] == "AI Manager Proposal":
                        if selected_choice not in {
                            "OWNER_SELECTED_MARKETING",
                            "OWNER_SELECTED_MANAGER",
                        }:
                            # Legacy generic approvals default to the Manager plan.
                            selected_choice = "OWNER_SELECTED_MANAGER"

                        source_description = str(row["description"] or "")
                        if selected_choice == "OWNER_SELECTED_MARKETING":
                            section_start = "<<<MARKETING_ORIGINAL_START>>>"
                            section_end = "<<<MARKETING_ORIGINAL_END>>>"
                            selected_label = "USULAN ASLI MARKETING"
                            handoff_title = f"Usulan Marketing: {row['title']}"[:180]
                        else:
                            section_start = "<<<MANAGER_PROPOSAL_START>>>"
                            section_end = "<<<MANAGER_PROPOSAL_END>>>"
                            selected_label = "REKOMENDASI MANAGER"
                            handoff_title = f"Usulan Manager: {row['title']}"[:180]

                        start_index = source_description.find(section_start)
                        end_index = source_description.find(
                            section_end,
                            start_index + len(section_start),
                        ) if start_index >= 0 else -1

                        if start_index >= 0 and end_index > start_index:
                            selected_text = source_description[
                                start_index + len(section_start):end_index
                            ].strip()
                            handoff_description = (
                                "PUBLISH_COMMUNITY_CONTENT\n"
                                f"KEPUTUSAN OWNER: MEMILIH {selected_label}.\n"
                                "INSTRUKSI: Jalankan hanya usulan terpilih di bawah ini. "
                                "Jangan menggabungkan atau menggantinya dengan opsi lain.\n\n"
                                f"{selected_text}"
                            )
                        else:
                            # Preserve the full approved proposal if markers are absent.
                            handoff_description = (
                                "PUBLISH_COMMUNITY_CONTENT\n"
                                f"KEPUTUSAN OWNER: {selected_label}.\n\n"
                                + source_description
                            )

                    # Buat task turunan untuk Marketing
                    con.execute(
                        """
                        INSERT INTO tasks (
                            task_id,
                            title,
                            description,
                            worker,
                            status,
                            needs_approval,
                            created_at,
                            updated_at,
                            parent_task_id
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            marketing_task_id,
                            handoff_title,
                            handoff_description,
                            "Marketing",
                            "APPROVED",
                            1,
                            iso(now),
                            iso(now),
                            row["task_id"],
                        ),
                    )

                    # Catat hubungan handoff
                    con.execute(
                        """
                        INSERT INTO task_handoffs (
                            source_task_id,
                            marketing_task_id,
                            created_at
                        )
                        VALUES (?, ?, ?)
                        """,
                        (
                            row["task_id"],
                            marketing_task_id,
                            iso(now),
                        ),
                    )

                    # Audit handoff
                    con.execute(
                        """
                        INSERT INTO audit_log (
                            at,
                            actor_id,
                            action,
                            task_id,
                            approval_id,
                            details_json
                        )
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            iso(now),
                            str(actor_id),
                            "TASK_HANDED_OFF_TO_MARKETING",
                            marketing_task_id,
                            approval_id,
                            json.dumps(
                                {
                                    "source_task_id": row["task_id"],
                                    "worker": "Marketing",
                                    "approval_status": "APPROVED",
                                    "owner_selection": selected_choice,
                                },
                                ensure_ascii=False,
                            ),
                        ),
                    )

                    message = (
                        "Persetujuan berhasil. "
                        "Tugas otomatis diteruskan "
                        "ke antrean Marketing."
                    )
                else:
                    message = (
                        "Persetujuan dicatat. "
                        "Tugas Marketing sudah pernah diteruskan."
                    )

            elif decision == "REJECTED":
                message = "Penolakan dan alasannya dicatat."

        return True, message

    def create_role_approval(
        self, *, title: str, description: str, requested_by: int,
        ttl_hours: int, guild_id: int, role_name: str, purpose: str,
        permissions: dict[str, bool],
    ) -> tuple[str, str]:
        task_id, approval_id = uuid.uuid4().hex, uuid.uuid4().hex
        now = utc_now()
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                """INSERT INTO tasks (task_id,title,description,worker,status,needs_approval,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (task_id, title, description, "Discord Role Creation", "PENDING", 1, iso(now), iso(now)),
            )
            con.execute(
                """INSERT INTO approvals (approval_id,task_id,status,requested_by,created_at,expires_at)
                   VALUES (?,?,?,?,?,?)""",
                (approval_id, task_id, "PENDING", str(requested_by), iso(now), iso(now + timedelta(hours=ttl_hours))),
            )
            con.execute(
                """INSERT INTO role_creation_jobs
                   (approval_id,task_id,guild_id,role_name,purpose,permissions_json,status,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (approval_id, task_id, str(guild_id), role_name, purpose,
                 json.dumps(permissions, ensure_ascii=False), "PENDING", iso(now), iso(now)),
            )
            con.execute(
                """INSERT INTO audit_log (at,actor_id,action,task_id,approval_id,details_json)
                   VALUES (?,?,?,?,?,?)""",
                (iso(now), str(requested_by), "ROLE_CREATION_REQUESTED", task_id, approval_id,
                 json.dumps({"guild_id": str(guild_id), "role_name": role_name, "permissions": permissions}, ensure_ascii=False)),
            )
        return task_id, approval_id

    def get_role_creation_job(self, approval_id: str) -> dict[str, Any] | None:
        with self.connect() as con:
            row = con.execute(
                """SELECT j.*, a.status AS approval_status, t.status AS task_status
                   FROM role_creation_jobs j JOIN approvals a USING(approval_id)
                   JOIN tasks t USING(task_id) WHERE j.approval_id=?""", (approval_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_pending_role_approvals(self) -> list[str]:
        with self.connect() as con:
            rows = con.execute(
                """SELECT j.approval_id FROM role_creation_jobs j
                   JOIN approvals a USING(approval_id)
                   WHERE a.status='PENDING' AND j.status='PENDING'
                   ORDER BY j.created_at"""
            ).fetchall()
        return [r["approval_id"] for r in rows]

    def recover_role_creation_jobs(self) -> list[str]:
        """Return approved jobs safe to execute; quarantine interrupted CREATING jobs."""
        now = iso()
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            interrupted = con.execute(
                "SELECT approval_id,task_id FROM role_creation_jobs WHERE status='CREATING'"
            ).fetchall()
            for row in interrupted:
                note = "Proses terhenti saat pembuatan role. Perlu pemeriksaan manual; tidak dicoba ulang otomatis."
                con.execute(
                    "UPDATE role_creation_jobs SET status='FAILED',error=?,updated_at=? WHERE approval_id=? AND status='CREATING'",
                    (note, now, row["approval_id"]),
                )
                con.execute(
                    "UPDATE tasks SET status='FAILED',result=?,updated_at=? WHERE task_id=? AND status='RUNNING'",
                    (note, now, row["task_id"]),
                )
                con.execute(
                    "INSERT INTO audit_log (at,actor_id,action,task_id,approval_id,details_json) VALUES (?,?,?,?,?,?)",
                    (now, "system", "ROLE_CREATION_INTERRUPTED", row["task_id"], row["approval_id"],
                     json.dumps({"note": note}, ensure_ascii=False)),
                )
            rows = con.execute(
                """SELECT j.approval_id FROM role_creation_jobs j
                   JOIN approvals a USING(approval_id)
                   WHERE j.status='PENDING' AND a.status='APPROVED'
                   ORDER BY j.created_at"""
            ).fetchall()
        return [row["approval_id"] for row in rows]

    def claim_role_creation(self, approval_id: str) -> dict[str, Any] | None:
        now = iso()
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                """SELECT j.*, a.status AS approval_status FROM role_creation_jobs j
                   JOIN approvals a USING(approval_id) WHERE j.approval_id=?""", (approval_id,)
            ).fetchone()
            if not row or row["approval_status"] != "APPROVED" or row["status"] != "PENDING":
                return None
            changed = con.execute(
                "UPDATE role_creation_jobs SET status='CREATING',updated_at=? WHERE approval_id=? AND status='PENDING'",
                (now, approval_id),
            )
            if changed.rowcount != 1:
                return None
            con.execute("UPDATE tasks SET status='RUNNING',updated_at=? WHERE task_id=? AND status='APPROVED'", (now, row["task_id"]))
            con.execute(
                "INSERT INTO audit_log (at,actor_id,action,task_id,approval_id,details_json) VALUES (?,?,?,?,?,?)",
                (now, "system", "ROLE_CREATION_CLAIMED", row["task_id"], approval_id, "{}"),
            )
            return dict(row)

    def finish_role_creation(self, approval_id: str, *, success: bool, role_id: int | None = None, error: str | None = None) -> bool:
        now = iso()
        status = "COMPLETED" if success else "FAILED"
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT task_id FROM role_creation_jobs WHERE approval_id=? AND status='CREATING'", (approval_id,)).fetchone()
            if not row:
                return False
            con.execute(
                "UPDATE role_creation_jobs SET status=?,role_id=?,error=?,updated_at=? WHERE approval_id=? AND status='CREATING'",
                (status, str(role_id) if role_id else None, (error or "")[:1000] or None, now, approval_id),
            )
            con.execute("UPDATE tasks SET status=?,result=?,updated_at=? WHERE task_id=? AND status='RUNNING'",
                        (status, (f"role_id={role_id}" if success else (error or "Gagal membuat role"))[:2000], now, row["task_id"]))
            con.execute(
                "INSERT INTO audit_log (at,actor_id,action,task_id,approval_id,details_json) VALUES (?,?,?,?,?,?)",
                (now, "Pak Camat", f"ROLE_CREATION_{status}", row["task_id"], approval_id,
                 json.dumps({"role_id": role_id, "error": error}, ensure_ascii=False)),
            )
            return True

    def list_pending_approvals(self) -> list[str]:
        with self.connect() as con:
            rows = con.execute(
                """
                SELECT approval_id FROM approvals
                WHERE status = 'PENDING'
                ORDER BY created_at
                """
            ).fetchall()

        return [row["approval_id"] for row in rows]


    def create_direct_task(
        self,
        *,
        title: str,
        description: str,
        worker: str = "Marketing",
        requested_by: str = "AI Manager",
        parent_task_id: str | None = None,
    ) -> str:
        """Membuat tugas Marketing tanpa approval Owner."""
        if worker != "Marketing":
            raise ValueError(
                "Eksekusi langsung hanya diizinkan untuk Marketing."
            )

        if not title.strip() or not description.strip():
            raise ValueError("Judul dan deskripsi tugas wajib diisi.")

        task_id = uuid.uuid4().hex
        now = iso()

        with self.connect() as con:
            con.execute(
                """
                INSERT INTO tasks (
                    task_id, title, description, worker, status,
                    needs_approval, created_at, updated_at,
                    parent_task_id
                )
                VALUES (?, ?, ?, ?, 'APPROVED', 0, ?, ?, ?)
                """,
                (
                    task_id, title.strip(), description.strip(),
                    worker, now, now, parent_task_id,
                ),
            )

            con.execute(
                """
                INSERT INTO audit_log (
                    at, actor_id, action, task_id, details_json
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    now, str(requested_by), "DIRECT_TASK_CREATED",
                    task_id,
                    json.dumps(
                        {"worker": worker, "needs_approval": False, "execution_mode": "owner_direct"},
                        ensure_ascii=False,
                    ),
                ),
            )

        return task_id

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.connect() as con:
            row = con.execute(
                "SELECT * FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()

        return dict(row) if row else None

    def claim_approved_task(
        self,
        worker: str = "Marketing",
    ) -> dict[str, Any] | None:
        """Klaim satu tugas yang disetujui secara atomik."""
        now = iso()

        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")

            row = con.execute(
                """
                SELECT task_id, title, description, worker, needs_approval
                FROM tasks
                WHERE status = 'APPROVED' AND worker = ?
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (worker,),
            ).fetchone()

            if row is None:
                return None

            updated = con.execute(
                """
                UPDATE tasks
                SET status = 'RUNNING', updated_at = ?
                WHERE task_id = ? AND status = 'APPROVED'
                """,
                (now, row["task_id"]),
            )

            if updated.rowcount != 1:
                return None

            con.execute(
                """
                INSERT INTO audit_log
                    (at, actor_id, action, task_id, details_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    now, "system", "TASK_CLAIMED", row["task_id"],
                    json.dumps({"worker": worker}, ensure_ascii=False),
                ),
            )

            return dict(row)

    def finish_task(
        self,
        task_id: str,
        *,
        result: str,
        success: bool = True,
        worker: str = "Marketing",
    ) -> bool:
        """Simpan hasil tugas yang sedang berjalan."""
        now = iso()
        status = "COMPLETED" if success else "FAILED"

        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")

            updated = con.execute(
                """
                UPDATE tasks
                SET status = ?, result = ?, updated_at = ?
                WHERE task_id = ? AND worker = ? AND status = 'RUNNING'
                """,
                (status, result, now, task_id, worker),
            )

            if updated.rowcount != 1:
                return False

            con.execute(
                """
                INSERT INTO audit_log
                    (at, actor_id, action, task_id, details_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    now, worker, f"TASK_{status}", task_id,
                    json.dumps(
                        {"result": result[:500]},
                        ensure_ascii=False,
                    ),
                ),
            )

            return True
    
    def reserve_marketing_publication(self, action_key: str, task_id: str) -> tuple[bool, str]:
        """Reserve a campaign key before sending; prevents cross-task duplicates."""
        now = iso()
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute(
                "SELECT task_id, status, message_url FROM marketing_publications WHERE action_key = ?",
                (action_key,),
            ).fetchone()
            if existing and existing["status"] != "FAILED":
                return False, (
                    f"Aksi serupa sudah tercatat dengan status {existing['status']} "
                    f"(task {existing['task_id'][:8]}). "
                    f"URL: {existing['message_url'] or 'belum tersedia'}"
                )
            if existing and existing["status"] == "FAILED":
                con.execute(
                    """UPDATE marketing_publications
                       SET task_id = ?, status = 'RESERVED', channel_id = NULL,
                           message_id = NULL, message_url = NULL, updated_at = ?
                       WHERE action_key = ? AND status = 'FAILED'""",
                    (task_id, now, action_key),
                )
            else:
                con.execute(
                    """INSERT INTO marketing_publications
                       (action_key, task_id, status, created_at, updated_at)
                       VALUES (?, ?, 'RESERVED', ?, ?)""",
                    (action_key, task_id, now, now),
                )
            return True, "RESERVED"

    def finish_marketing_publication(
        self, task_id: str, *, success: bool,
        channel_id: int | str | None = None,
        message_id: int | str | None = None,
        message_url: str | None = None,
    ) -> bool:
        now = iso()
        status = "PUBLISHED" if success else "FAILED"
        with self.connect() as con:
            updated = con.execute(
                """UPDATE marketing_publications
                   SET status = ?, channel_id = COALESCE(?, channel_id),
                       message_id = COALESCE(?, message_id),
                       message_url = COALESCE(?, message_url), updated_at = ?
                   WHERE task_id = ? AND status = 'RESERVED'""",
                (status, str(channel_id) if channel_id is not None else None,
                 str(message_id) if message_id is not None else None,
                 message_url, now, task_id),
            )
            return updated.rowcount == 1

    def mark_marketing_publication_uncertain(self, task_id: str, action_key: str) -> bool:
        """Keep the idempotency reservation locked until an Owner resolves uncertainty."""
        now = iso()
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute(
                "SELECT status FROM marketing_publications WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if row is None or row["status"] != "RESERVED":
                return False
            con.execute(
                """INSERT INTO marketing_publication_incidents
                   (task_id, action_key, status, created_at)
                   VALUES (?, ?, 'OPEN', ?)
                   ON CONFLICT(task_id) DO NOTHING""",
                (task_id, action_key, now),
            )
            con.execute(
                """INSERT INTO audit_log
                   (at, actor_id, action, task_id, details_json)
                   VALUES (?, 'Marketing', 'PUBLICATION_STATE_UNCERTAIN', ?, ?)""",
                (now, task_id, json.dumps({"action_key": action_key}, ensure_ascii=False)),
            )
            return True

    def resolve_marketing_publication_incident(
        self, task_id: str, *, decision: str, owner_id: str
    ) -> tuple[bool, str]:
        """Apply one audited Owner decision; no repeated decisions are accepted."""
        if decision not in {"PUBLISHED", "RETRY"}:
            return False, "Keputusan harus PUBLISHED atau RETRY."
        now = iso()
        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            incident = con.execute(
                "SELECT status FROM marketing_publication_incidents WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if incident is None or incident["status"] != "OPEN":
                return False, "Insiden tidak ditemukan atau sudah diputuskan."
            publication = con.execute(
                "SELECT action_key, status FROM marketing_publications WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if publication is None or publication["status"] != "RESERVED":
                return False, "Reservasi publikasi tidak lagi berada pada status tidak pasti."
            if decision == "PUBLISHED":
                con.execute(
                    """UPDATE marketing_publications SET status='PUBLISHED', updated_at=?
                       WHERE task_id=? AND status='RESERVED'""", (now, task_id)
                )
                con.execute(
                    """UPDATE tasks SET status='COMPLETED', result=?, updated_at=?
                       WHERE task_id=?""",
                    ("Owner mengonfirmasi publikasi sudah terbit; bukti pesan perlu diperiksa manual.", now, task_id),
                )
            else:
                con.execute(
                    """UPDATE marketing_publications SET status='FAILED', updated_at=?
                       WHERE task_id=? AND status='RESERVED'""", (now, task_id)
                )
                con.execute(
                    """UPDATE tasks SET status='APPROVED', result=?, updated_at=?
                       WHERE task_id=?""",
                    ("Owner mengizinkan retry setelah memeriksa bahwa publikasi belum terbit.", now, task_id),
                )
            con.execute(
                """UPDATE marketing_publication_incidents
                   SET status='RESOLVED', decision=?, decided_by=?, decided_at=?
                   WHERE task_id=? AND status='OPEN'""",
                (decision, str(owner_id), now, task_id),
            )
            con.execute(
                """INSERT INTO audit_log
                   (at, actor_id, action, task_id, details_json)
                   VALUES (?, ?, ?, ?, ?)""",
                (now, str(owner_id), "MARKETING_PUBLICATION_OWNER_DECISION", task_id,
                 json.dumps({"decision": decision, "action_key": publication["action_key"]}, ensure_ascii=False)),
            )
            return True, (
                "Status publikasi ditandai sudah terbit."
                if decision == "PUBLISHED"
                else "Retry diizinkan Owner; tugas dikembalikan ke antrean Marketing."
            )

    def retry_failed_marketing_task(
        self,
        task_id: str,
        *,
        actor_id: str,
    ) -> tuple[bool, str]:
        """Requeue only an AI-inference failure from an approved proposal."""

        now = iso()

        with self.connect() as con:
            con.execute("BEGIN IMMEDIATE")

            row = con.execute(
                """
                SELECT
                    t.task_id,
                    t.title,
                    t.description,
                    t.worker,
                    t.status,
                    t.result,
                    t.parent_task_id,
                    p.worker AS parent_worker,
                    p.status AS parent_status,
                    a.status AS approval_status
                FROM tasks t
                JOIN tasks p
                    ON p.task_id = t.parent_task_id
                JOIN approvals a
                    ON a.task_id = p.task_id
                WHERE t.task_id = ?
                """,
                (task_id,),
            ).fetchone()

            if row is None:
                return False, "Tugas tidak ditemukan atau bukan tugas turunan proposal."

            if row["worker"] != "Marketing":
                return False, "Tugas ini bukan milik Marketing."

            if row["status"] != "FAILED":
                return False, (
                    f"Tugas tidak berstatus FAILED "
                    f"(status saat ini: {row['status']})."
                )

            if row["parent_worker"] != "AI Manager Proposal":
                return False, "Tugas bukan berasal dari proposal Manager."

            if row["parent_status"] != "APPROVED":
                return False, "Proposal induk belum disetujui Owner."

            if row["approval_status"] != "APPROVED":
                return False, "Persetujuan Owner tidak ditemukan atau tidak valid."

            if "PUBLISH_COMMUNITY_CONTENT" not in row["description"]:
                return False, "Tugas bukan publikasi komunitas yang diizinkan."

            previous_result = row["result"] or ""

            retryable_errors = (
                "InferenceUnavailable",
                "Inference HTTP 503",
                "Inference HTTP 429",
                "Inference HTTP 502",
                "Inference HTTP 504",
                "Inference endpoint unavailable",
            )

            if not any(
                error in previous_result
                for error in retryable_errors
            ):
                return False, (
                    "Retry otomatis hanya diizinkan untuk "
                    "kegagalan layanan AI yang dikenali."
                )

            updated = con.execute(
                """
                UPDATE tasks
                SET status = 'APPROVED',
                    result = NULL,
                    updated_at = ?
                WHERE task_id = ?
                  AND status = 'FAILED'
                """,
                (now, task_id),
            )

            if updated.rowcount != 1:
                return False, "Status tugas berubah. Coba periksa kembali."

            con.execute(
                """
                INSERT INTO audit_log (
                    at, actor_id, action, task_id, details_json
                )
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    now,
                    str(actor_id),
                    "MARKETING_TASK_REQUEUED",
                    task_id,
                    json.dumps(
                        {
                            "previous_status": "FAILED",
                            "new_status": "APPROVED",
                            "previous_result": previous_result[:500],
                        },
                        ensure_ascii=False,
                    ),
                ),
            )

        return True, (
            f"Tugas `{task_id[:8]}` berhasil dikembalikan "
            "ke antrean Marketing."
        )


    def count_task_lineage(self, task_id: str) -> int:
        """Count the proposal tree rooted at this task."""
        with self.connect() as con:
            row = con.execute(
                """
                WITH RECURSIVE ancestors(id, parent_id) AS (
                    SELECT task_id, parent_task_id
                    FROM tasks WHERE task_id = ?
                    UNION ALL
                    SELECT t.task_id, t.parent_task_id
                    FROM tasks t
                    JOIN ancestors a ON t.task_id = a.parent_id
                ), root(id) AS (
                    SELECT id FROM ancestors
                    WHERE parent_id IS NULL LIMIT 1
                ), descendants(id) AS (
                    SELECT id FROM root
                    UNION ALL
                    SELECT t.task_id FROM tasks t
                    JOIN descendants d ON t.parent_task_id = d.id
                )
                SELECT COUNT(*) AS n FROM descendants
                """,
                (task_id,),
            ).fetchone()

        return int(row["n"] if row else 0)
