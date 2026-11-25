"""Encrypted full-system backup for persistent KOTA KITA data."""
import asyncio
import io
import json
import os
import shutil
import sqlite3
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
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

    databases = [
        ("ai_workers", _project_path(config.DB_PATH)),
        ("camat_exp", _project_path(config.CAMAT_EXP_DB_PATH)),
        ("polisi", _project_path(config.POLISI_DB_PATH)),
    ]
    monitor_db = _project_path(config.TELEGRAM_MONITOR_DB_PATH)
    if monitor_db.is_file():
        databases.append(("telegram_monitor", monitor_db))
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


def restore_backup(encrypted_backup: str, destination: str, encryption_key: str) -> dict:
    """Safely restore a verified encrypted backup into a new, empty path."""
    if not encryption_key:
        raise RuntimeError("Backup encryption key is required.")
    from cryptography.fernet import Fernet

    target = Path(destination).resolve()
    if target.exists():
        raise FileExistsError("Restore destination must not already exist.")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".kota-restore-", dir=target.parent))
    try:
        payload = Fernet(encryption_key.encode("utf-8")).decrypt(
            Path(encrypted_backup).read_bytes()
        )
        with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
            names = set(bundle.namelist())
            if "manifest.json" not in names:
                raise ValueError("Backup manifest is missing.")
            manifest = json.loads(bundle.read("manifest.json"))
            if manifest.get("format_version") != 1:
                raise ValueError("Unsupported backup format.")
            databases = manifest.get("databases")
            required_databases = {"ai_workers", "camat_exp", "polisi"}
            allowed_databases = required_databases | {"telegram_monitor"}
            if (
                not isinstance(databases, list)
                or not required_databases.issubset(databases)
                or not set(databases).issubset(allowed_databases)
            ):
                raise ValueError("Backup does not contain the required databases.")

            for info in bundle.infolist():
                relative = PurePosixPath(info.filename)
                if relative.is_absolute() or ".." in relative.parts or "\\" in info.filename:
                    raise ValueError("Unsafe path in backup archive.")
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError("Symbolic links are not allowed in backup archives.")
                output = staging.joinpath(*relative.parts)
                if info.is_dir():
                    output.mkdir(parents=True, exist_ok=True, mode=0o700)
                    continue
                output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with bundle.open(info) as source, output.open("xb") as dest:
                    shutil.copyfileobj(source, dest)
                os.chmod(output, 0o600)

        for label in databases:
            database = staging / "databases" / (label + ".sqlite3")
            if not database.is_file():
                raise ValueError(f"Backup database is missing: {label}")
            with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as conn:
                check = conn.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise RuntimeError(f"Restored database failed integrity check: {label}")

        os.chmod(staging, 0o700)
        os.replace(staging, target)
        return {"ok": True, "destination": str(target), "databases": databases}
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
