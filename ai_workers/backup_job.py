"""Encrypted full-system backup and inspection-only restore for KOTA KITA."""
from __future__ import annotations

import argparse
import asyncio
import logging
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from . import config
from .drive_backup import download_file, list_backups, upload_file
from .polisi_storage import _validate_pending, _validate_violations
from .storage import (
    _STREAM_MAGIC, decrypt_file_streaming, encrypt_file_streaming,
    is_sensitive_file, prune_old_files, snapshot_sqlite,
)


_BACKUP_LOCK = threading.Lock()
_REQUIRED_DATABASES = {"ai_workers", "camat_exp", "polisi"}
_ALLOWED_DATABASES = _REQUIRED_DATABASES | {"telegram_monitor"}
_ALLOWED_STATE_FILES = {"violations.json", "pending_punishments.json"}
_MAX_ARCHIVE_FILES = 5000
_MAX_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024


def _project_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else config.PROJECT_ROOT / path


def _legacy_state_path(filename: str) -> Path:
    """Prefer json/ while still reading root-level files from older deployments."""
    moved = _project_path(f"json/{filename}")
    previous = _project_path(filename)
    return moved if moved.exists() or not previous.exists() else previous


def _run_backup() -> dict:
    if not config.BACKUP_ENCRYPTION_KEY:
        raise RuntimeError("Backup encryption key is required; no backup was created.")

    with _BACKUP_LOCK:
        return _create_backup()


def _create_backup() -> dict:
    backup_dir = _project_path(config.BACKUP_DIR)
    if backup_dir.is_symlink():
        raise RuntimeError("Backup directory must not be a symlink.")
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(backup_dir, 0o700)

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    fd, archive_name = tempfile.mkstemp(
        prefix=f"kota-kita-full-{stamp}-", suffix=".zip", dir=backup_dir
    )
    os.close(fd)
    archive = Path(archive_name)
    os.chmod(archive, 0o600)
    snapshots: list[tuple[str, Path]] = []

    databases = [
        ("ai_workers", _project_path(config.DB_PATH)),
        ("camat_exp", _project_path(config.CAMAT_EXP_DB_PATH)),
        ("polisi", _project_path(config.POLISI_DB_PATH)),
    ]
    monitor_db = _project_path(config.TELEGRAM_MONITOR_DB_PATH)
    if monitor_db.is_file():
        databases.append(("telegram_monitor", monitor_db))

    state_files = (
        _legacy_state_path("violations.json"),
        _legacy_state_path("pending_punishments.json"),
    )
    try:
        for label, db_path in databases:
            snapshot = Path(snapshot_sqlite(str(db_path), str(backup_dir), label))
            snapshots.append((label, snapshot))

        reports_dir = _project_path(config.REPORTS_DIR)
        included_state: list[str] = []
        included_reports = 0
        report_files = []
        if reports_dir.is_dir() and not reports_dir.is_symlink():
            report_files = [
                path for path in reports_dir.rglob("*")
                if path.is_file() and not path.is_symlink()
            ]
        report_files = [
            report for report in report_files
            if not is_sensitive_file(report.relative_to(reports_dir))
        ]
        state_candidates = [
            path for path in state_files
            if path.is_file() and not path.is_symlink()
        ]
        expected_entries = (
            len(snapshots) + len(state_candidates) + len(report_files) + 1
        )
        if expected_entries > _MAX_ARCHIVE_FILES:
            raise ValueError("Backup contains more files than restore allows.")

        with zipfile.ZipFile(
            archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3
        ) as bundle:
            for label, snapshot in snapshots:
                bundle.write(snapshot, f"databases/{label}.sqlite3")

            for state_file in state_candidates:
                try:
                    state = json.loads(state_file.read_text(encoding="utf-8"))
                    if state_file.name == "violations.json":
                        _validate_violations(state)
                    else:
                        _validate_pending(state)
                except (OSError, UnicodeError, ValueError) as exc:
                    raise ValueError(
                        f"Cannot back up invalid legacy state file: {state_file.name}"
                    ) from exc
                bundle.write(state_file, f"state/{state_file.name}")
                included_state.append(state_file.name)

            for report in report_files:
                relative_report = report.relative_to(reports_dir)
                archive_name = "reports/" + str(relative_report)
                _validate_archive_path(archive_name)
                bundle.write(report, archive_name)
                included_reports += 1

            manifest = {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "databases": [label for label, _ in snapshots],
                "state_files": included_state,
                "reports_included": included_reports > 0,
                "format_version": 1,
            }
            bundle.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )
            entries = bundle.infolist()
            if len(entries) > _MAX_ARCHIVE_FILES:
                raise ValueError("Backup contains more files than restore allows.")
            if sum(info.file_size for info in entries) > _MAX_UNCOMPRESSED_BYTES:
                raise ValueError("Backup exceeds the maximum restorable size.")

        encrypted = Path(
            encrypt_file_streaming(str(archive), config.BACKUP_ENCRYPTION_KEY)
        )
        os.chmod(encrypted, 0o600)
        prune_old_files(str(backup_dir), keep=3)

        uploaded = []
        if config.DRIVE_ENABLED:
            active_db = _project_path(config.DB_PATH).resolve()
            emergency_db = _project_path(config.DB2_PATH).resolve()
            backup_category = (
                "DATABASE_ALTERNATIF" if active_db == emergency_db
                else "DATABASE_UTAMA"
            )
            response = upload_file(str(encrypted), category=backup_category)
            if not isinstance(response, dict) or not response.get("id") or not response.get("verified"):
                raise RuntimeError("Google Drive did not verify the encrypted backup upload.")
            uploaded.append(response)

            # env.example is the sanitized operational configuration template;
            # never read or upload the live .env file.
            config_template = config.PROJECT_ROOT / "env.example"
            if config_template.is_file() and not config_template.is_symlink():
                config_copy = backup_dir / ("kota-kita-config-" + stamp + ".env.example")
                try:
                    shutil.copyfile(config_template, config_copy)
                    encrypted_config = Path(
                        encrypt_file_streaming(
                            str(config_copy), config.BACKUP_ENCRYPTION_KEY
                        )
                    )
                    config_upload = upload_file(
                        str(encrypted_config), category="KONFIGURASI"
                    )
                    if not config_upload.get("verified"):
                        raise RuntimeError("Sanitized configuration upload was not verified.")
                    uploaded.append(config_upload)
                finally:
                    config_copy.unlink(missing_ok=True)
                    (backup_dir / (config_copy.name + ".enc")).unlink(missing_ok=True)

            remote_manifest = {
                "created_at": manifest["created_at"],
                "backup_file": encrypted.name,
                "drive_file_id": response["id"],
                "sha256": response["sha256"],
                "backup_category": backup_category,
                "databases": manifest["databases"],
                "state_files": manifest["state_files"],
                "format_version": 1,
            }
            manifest_path = backup_dir / (encrypted.name + ".manifest.json")
            try:
                manifest_path.write_text(
                    json.dumps(remote_manifest, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                os.chmod(manifest_path, 0o600)
                manifest_upload = upload_file(
                    str(manifest_path), category="MANIFEST_BACKUP"
                )
                if not manifest_upload.get("verified"):
                    raise RuntimeError("Google Drive manifest upload was not verified.")
                uploaded.append(manifest_upload)
            finally:
                manifest_path.unlink(missing_ok=True)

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

    return result


async def create_and_upload_backup() -> dict:
    """Run blocking SQLite and HTTP work off the Discord event loop."""
    return await asyncio.to_thread(_run_backup)


def _validate_archive_path(name: str) -> PurePosixPath:
    relative = PurePosixPath(name)
    if (
        not name
        or relative.is_absolute()
        or ".." in relative.parts
        or "\\" in name
        or ":" in name
        or any(part in {"", "."} for part in relative.parts)
    ):
        raise ValueError("Unsafe path in backup archive.")
    return relative


def restore_backup(
    encrypted_backup: str, destination: str, encryption_key: str
) -> dict:
    """Decrypt and verify a backup into a new folder; never installs live databases."""
    if not encryption_key:
        raise RuntimeError("Backup encryption key is required.")
    from cryptography.fernet import Fernet

    destination_path = Path(destination)
    if destination_path.is_symlink():
        raise ValueError("Restore destination must not be a symlink.")
    target = destination_path.resolve()
    if target.exists():
        raise FileExistsError("Restore destination must not already exist.")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".kota-restore-", dir=target.parent))
    archive_path = staging / "decrypted-backup.zip"
    try:
        encrypted_path = Path(encrypted_backup)
        if encrypted_path.is_symlink() or not encrypted_path.is_file():
            raise FileNotFoundError(str(encrypted_path))
        with encrypted_path.open("rb") as encrypted_file:
            is_streaming = encrypted_file.read(len(_STREAM_MAGIC)) == _STREAM_MAGIC
        if is_streaming:
            decrypt_file_streaming(
                str(encrypted_path), encryption_key, str(archive_path)
            )
        else:
            payload = Fernet(encryption_key.encode("utf-8")).decrypt(
                encrypted_path.read_bytes()
            )
            archive_path.write_bytes(payload)
            os.chmod(archive_path, 0o600)
        with zipfile.ZipFile(archive_path) as bundle:
            infos = bundle.infolist()
            if len(infos) > _MAX_ARCHIVE_FILES:
                raise ValueError("Backup archive contains too many entries.")
            names = [info.filename for info in infos]
            if len(names) != len(set(names)):
                raise ValueError("Duplicate paths in backup archive are not allowed.")
            if "manifest.json" not in names:
                raise ValueError("Backup manifest is missing.")
            if sum(info.file_size for info in infos) > _MAX_UNCOMPRESSED_BYTES:
                raise ValueError("Backup archive exceeds the allowed uncompressed size.")

            manifest = json.loads(bundle.read("manifest.json"))
            if not isinstance(manifest, dict) or manifest.get("format_version") != 1:
                raise ValueError("Unsupported backup manifest.")
            databases = manifest.get("databases")
            state_files = manifest.get("state_files")
            if (
                not isinstance(databases, list)
                or len(databases) != len(set(databases))
                or not _REQUIRED_DATABASES.issubset(databases)
                or not set(databases).issubset(_ALLOWED_DATABASES)
            ):
                raise ValueError("Backup does not contain the required databases.")
            if (
                not isinstance(state_files, list)
                or len(state_files) != len(set(state_files))
                or not set(state_files).issubset(_ALLOWED_STATE_FILES)
            ):
                raise ValueError("Backup state-file manifest is invalid.")
            if not isinstance(manifest.get("reports_included"), bool):
                raise ValueError("Backup report manifest is invalid.")

            actual_databases: set[str] = set()
            actual_state: set[str] = set()
            actual_reports = 0
            for info in infos:
                relative = _validate_archive_path(info.filename)
                mode = (info.external_attr >> 16) & 0o170000
                if mode == 0o120000 or mode not in {0, 0o100000, 0o040000}:
                    raise ValueError("Only regular files and directories are allowed.")
                if info.is_dir():
                    continue

                parts = relative.parts
                if info.filename == "manifest.json":
                    pass
                elif len(parts) == 2 and parts[0] == "databases":
                    label = parts[1]
                    if label != Path(label).name or not label.endswith(".sqlite3"):
                        raise ValueError("Invalid database path in backup.")
                    actual_databases.add(label.removesuffix(".sqlite3"))
                elif len(parts) == 2 and parts[0] == "state":
                    if parts[1] not in _ALLOWED_STATE_FILES:
                        raise ValueError("Unexpected state file in backup.")
                    actual_state.add(parts[1])
                elif parts[0] == "reports" and len(parts) > 1:
                    if is_sensitive_file(Path(*parts[1:])):
                        raise ValueError("Sensitive file found in backup reports.")
                    actual_reports += 1
                else:
                    raise ValueError("Unexpected file in backup archive.")

                output = staging.joinpath(*parts)
                output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with bundle.open(info) as source, output.open("xb") as dest_file:
                    copied = 0
                    while chunk := source.read(1024 * 1024):
                        copied += len(chunk)
                        if copied > info.file_size:
                            raise ValueError("Archive entry size does not match its header.")
                        dest_file.write(chunk)
                    if copied != info.file_size:
                        raise ValueError("Archive entry is truncated.")
                os.chmod(output, 0o600)

            if actual_databases != set(databases):
                raise ValueError("Database files do not match the backup manifest.")
            if actual_state != set(state_files):
                raise ValueError("State files do not match the backup manifest.")
            if bool(actual_reports) != manifest["reports_included"]:
                raise ValueError("Report files do not match the backup manifest.")

        for label in databases:
            database = staging / "databases" / f"{label}.sqlite3"
            with sqlite3.connect(
                database.resolve().as_uri() + "?mode=ro", uri=True
            ) as conn:
                check = conn.execute("PRAGMA integrity_check").fetchone()
            if not check or check[0] != "ok":
                raise RuntimeError(f"Restored database failed integrity check: {label}")

        state_dir = staging / "state"
        violations_file = state_dir / "violations.json"
        pending_file = state_dir / "pending_punishments.json"
        if violations_file.exists():
            _validate_violations(json.loads(violations_file.read_text(encoding="utf-8")))
        if pending_file.exists():
            _validate_pending(json.loads(pending_file.read_text(encoding="utf-8")))

        archive_path.unlink(missing_ok=True)
        os.chmod(staging, 0o700)
        os.rename(staging, target)
        return {"ok": True, "destination": str(target), "databases": databases}
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def restore_latest_drive_backup(destination: str) -> dict:
    """Restore newest valid encrypted Drive backup, falling back to older copies."""
    if not config.DRIVE_ENABLED:
        raise RuntimeError("Google Drive backup is disabled.")
    candidates = (
        list_backups("DATABASE_UTAMA")
        + list_backups("DATABASE_ALTERNATIF")
    )
    candidates.sort(
        key=lambda item: item.get("createdTime", ""),
        reverse=True,
    )
    failures = []
    staging = Path(tempfile.mkdtemp(prefix="kota-drive-restore-", dir=config.PROJECT_ROOT))
    try:
        for index, item in enumerate(candidates):
            file_id = item.get("id")
            name = item.get("name", "")
            if not file_id or not isinstance(name, str) or not name.endswith(".zip.enc"):
                continue
            # Drive filenames are untrusted input; never use them as local paths.
            downloaded = staging / f"candidate-{index}.zip.enc"
            try:
                download_file(file_id, str(downloaded))
                result = restore_backup(
                    str(downloaded), destination, config.BACKUP_ENCRYPTION_KEY
                )
                result["drive_file_id"] = file_id
                result["source"] = "google_drive"
                return result
            except FileExistsError:
                raise
            except Exception as exc:
                failures.append(f"{name[:100]}:{type(exc).__name__}")
        raise RuntimeError(
            "No valid Google Drive backup could be restored. "
            + (", ".join(failures[:10]) or "No encrypted backup files found.")
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="KOTA KITA encrypted backup utility"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="run one complete encrypted backup immediately",
    )
    args = parser.parse_args()
    if not args.once:
        parser.error("gunakan --once untuk menjalankan backup satu kali")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        result = asyncio.run(create_and_upload_backup())
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception:
        logging.exception("Backup manual KOTA KITA gagal.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
