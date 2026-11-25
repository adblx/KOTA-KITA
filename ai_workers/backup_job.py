"""Backup orchestration. Call from an owner-only command or scheduler."""
import asyncio
from pathlib import Path
from . import config
from .storage import snapshot_sqlite, encrypt_file, make_report_archive, prune_old_files
from .drive_backup import upload_file

def _run_backup() -> dict:
    if not config.BACKUP_ENCRYPTION_KEY:
        raise RuntimeError("Backup encryption key is required; no backup was created.")
    Path(config.BACKUP_DIR).mkdir(parents=True, exist_ok=True)
    db_snapshot = snapshot_sqlite(config.DB_PATH, config.BACKUP_DIR)
    db_snapshot = encrypt_file(db_snapshot, config.BACKUP_ENCRYPTION_KEY)
    uploaded = []
    if config.DRIVE_ENABLED:
        uploaded.append(upload_file(db_snapshot))
    report_archive = make_report_archive(config.REPORTS_DIR, config.BACKUP_DIR)
    if report_archive:
        # Reports may include private content; encrypt if a key is configured.
        report_archive = encrypt_file(report_archive, config.BACKUP_ENCRYPTION_KEY)
        if config.DRIVE_ENABLED:
            uploaded.append(upload_file(report_archive))
    prune_old_files(config.BACKUP_DIR, keep=3)
    return {"ok": True, "database_backup": Path(db_snapshot).name,
            "report_archive": Path(report_archive).name if report_archive else None,
            "drive_enabled": config.DRIVE_ENABLED, "uploaded_count": len(uploaded)}

async def create_and_upload_backup() -> dict:
    """Run blocking SQLite/HTTP work off the Discord event loop."""
    return await asyncio.to_thread(_run_backup)
