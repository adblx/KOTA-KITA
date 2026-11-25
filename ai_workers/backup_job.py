"""Encrypted full-system backup for persistent KOTA KITA data."""
import asyncio
import json
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .storage import snapshot_sqlite, encrypt_file, prune_old_files
from .drive_backup import upload_file


def _project_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else config.PROJECT_ROOT / path


def _run_backup() -> dict:
    if not config.BACKUP_ENCRYPTION_KEY:
        raise RuntimeError("Backup encryption key is required; no backup was created.")

    backup_dir = _project_path(config.BACKUP_DIR)
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(backup_dir, 0o700)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    archive = backup_dir / ("kota-kita-full-" + stamp + ".zip")
    snapshots = []

    databases = (
        ("ai_workers", _project_path(config.DB_PATH)),
        ("camat_exp", _project_path(config.CAMAT_EXP_DB_PATH)),
        ("polisi", _project_path(config.POLISI_DB_PATH)),
    )
    state_files = (
        _project_path("violations.json"),
        _project_path("pending_punishments.json"),
    )

    try:
        for label, db_path in databases:
            snapshot = Path(snapshot_sqlite(str(db_path), str(backup_dir), label))
            os.chmod(snapshot, 0o600)
            snapshots.append((label, snapshot))

        with zipfile.ZipFile(
            archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3
        ) as bundle:
            for label, snapshot in snapshots:
                bundle.write(snapshot, "databases/" + label + ".sqlite3")

            included_state = []
            for state_file in state_files:
                if state_file.is_file():
                    bundle.write(state_file, "state/" + state_file.name)
                    included_state.append(state_file.name)

            reports_dir = _project_path(config.REPORTS_DIR)
            if reports_dir.is_dir():
                for report in reports_dir.rglob("*"):
                    if not report.is_file():
                        continue
                    if report.name.lower() in {
                        ".env", "token", "secrets.json", "credentials.json"
                    } or report.suffix.lower() in {".key", ".pem"}:
                        continue
                    bundle.write(
                        report,
                        "reports/" + str(report.relative_to(reports_dir)),
                    )

            manifest = {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "databases": [label for label, _ in snapshots],
                "state_files": included_state,
                "reports_included": reports_dir.is_dir(),
                "format_version": 1,
            }
            bundle.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )

        os.chmod(archive, 0o600)
        encrypted = Path(encrypt_file(str(archive), config.BACKUP_ENCRYPTION_KEY))
        os.chmod(encrypted, 0o600)

        uploaded = []
        if config.DRIVE_ENABLED:
            uploaded.append(upload_file(str(encrypted)))

        result = {
            "ok": True,
            "backup_file": encrypted.name,
            "database_count": len(snapshots),
            "state_file_count": len(manifest["state_files"]),
            "drive_enabled": config.DRIVE_ENABLED,
            "uploaded_count": len(uploaded),
        }
    finally:
        for _, snapshot in snapshots:
            snapshot.unlink(missing_ok=True)
        archive.unlink(missing_ok=True)

    prune_old_files(str(backup_dir), keep=3)
    return result


async def create_and_upload_backup() -> dict:
    """Run blocking SQLite/HTTP work off the Discord event loop."""
    return await asyncio.to_thread(_run_backup)
