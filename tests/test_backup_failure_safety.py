"""Failure-path safety tests for encrypted backups."""
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet

from ai_workers import backup_job
from ai_workers.storage import encrypt_file_streaming


def test_encryption_interruption_keeps_plaintext_source_and_removes_partial_output():
    with TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "backup.zip"
        source.write_bytes(b"backup payload")

        with patch("ai_workers.storage.os.fsync", side_effect=OSError("interrupted")):
            with pytest.raises(OSError, match="interrupted"):
                encrypt_file_streaming(str(source), Fernet.generate_key().decode())

        assert source.read_bytes() == b"backup payload"
        assert not (root / "backup.zip.enc").exists()
        assert list(root.glob("*.tmp")) == []


def test_interrupted_backup_removes_snapshots_and_archive_and_preserves_databases():
    with TemporaryDirectory() as temp:
        root = Path(temp)
        data = root / "data"
        data.mkdir()
        sources = []
        for name in ("ai_workers.sqlite3", "camat_exp.sqlite3", "polisi.sqlite3"):
            path = data / name
            with sqlite3.connect(path) as conn:
                conn.execute("CREATE TABLE sample (value TEXT)")
                conn.execute("INSERT INTO sample VALUES ('original')")
            sources.append(path)

        real_snapshot = backup_job.snapshot_sqlite
        calls = 0

        def fail_on_second_snapshot(db_path, output_dir, label):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("simulated interruption")
            return real_snapshot(db_path, output_dir, label)

        with patch.multiple(
            backup_job.config,
            PROJECT_ROOT=root,
            DB_PATH="data/ai_workers.sqlite3",
            CAMAT_EXP_DB_PATH="data/camat_exp.sqlite3",
            POLISI_DB_PATH="data/polisi.sqlite3",
            TELEGRAM_MONITOR_DB_PATH="data/telegram_monitor.sqlite3",
            BACKUP_DIR="backups",
            REPORTS_DIR="reports",
            BACKUP_ENCRYPTION_KEY=Fernet.generate_key().decode(),
            DRIVE_ENABLED=False,
        ):
            with patch.object(
                backup_job, "snapshot_sqlite", side_effect=fail_on_second_snapshot
            ):
                with pytest.raises(OSError, match="simulated interruption"):
                    backup_job._run_backup()

        assert list((root / "backups").iterdir()) == []
        for path in sources:
            with sqlite3.connect(path) as conn:
                assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                assert conn.execute("SELECT value FROM sample").fetchone()[0] == "original"

def test_failed_restore_preserves_existing_restore_directory(tmp_path):
    destination = tmp_path / "previous-restore"
    destination.mkdir()
    marker = destination / "verified.txt"
    marker.write_text("intact", encoding="utf-8")
    with pytest.raises(FileExistsError):
        backup_job.restore_backup(
            str(tmp_path / "unused.enc"), str(destination),
            Fernet.generate_key().decode(),
        )
    assert marker.read_text(encoding="utf-8") == "intact"
    assert list(destination.iterdir()) == [marker]

def test_tampered_backup_restore_leaves_no_plaintext_or_staging_directory(tmp_path):
    key = Fernet.generate_key().decode()
    plaintext = tmp_path / "backup.zip"
    plaintext.write_bytes(b"private backup contents" * 1024)
    encrypted = Path(encrypt_file_streaming(str(plaintext), key))

    damaged = bytearray(encrypted.read_bytes())
    damaged[len(damaged) // 2] ^= 1
    encrypted.write_bytes(damaged)

    destination = tmp_path / "restored"
    with pytest.raises(Exception):
        backup_job.restore_backup(str(encrypted), str(destination), key)

    assert not destination.exists()
    assert list(tmp_path.glob(".kota-restore-*")) == []
    assert not list(tmp_path.glob("decrypted-backup.zip*"))

@pytest.mark.parametrize(
    ("filename", "contents"),
    [
        ("violations.json", "{broken json"),
        ("violations.json", '{"not-a-user-id": []}'),
        ("pending_punishments.json", '{"not": "a list"}'),
    ],
)
def test_backup_rejects_invalid_legacy_state_and_cleans_temporary_files(
    tmp_path, filename, contents
):
    data = tmp_path / "data"
    data.mkdir()
    for name in ("ai_workers.sqlite3", "camat_exp.sqlite3", "polisi.sqlite3"):
        with sqlite3.connect(data / name) as conn:
            conn.execute("CREATE TABLE sample (value TEXT)")
            conn.execute("INSERT INTO sample VALUES ('original')")

    state_dir = tmp_path / "json"
    state_dir.mkdir()
    (state_dir / filename).write_text(contents, encoding="utf-8")
    (tmp_path / "reports").mkdir()

    with patch.multiple(
        backup_job.config,
        PROJECT_ROOT=tmp_path,
        DB_PATH="data/ai_workers.sqlite3",
        CAMAT_EXP_DB_PATH="data/camat_exp.sqlite3",
        POLISI_DB_PATH="data/polisi.sqlite3",
        TELEGRAM_MONITOR_DB_PATH="data/telegram_monitor.sqlite3",
        BACKUP_DIR="backups",
        REPORTS_DIR="reports",
        BACKUP_ENCRYPTION_KEY=Fernet.generate_key().decode(),
        DRIVE_ENABLED=False,
    ):
        with pytest.raises(ValueError, match="invalid legacy state file"):
            backup_job._run_backup()

    assert list((tmp_path / "backups").iterdir()) == []
    for name in ("ai_workers.sqlite3", "camat_exp.sqlite3", "polisi.sqlite3"):
        with sqlite3.connect(data / name) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert conn.execute("SELECT value FROM sample").fetchone()[0] == "original"


def _configure_backup_paths(monkeypatch, root, key):
    monkeypatch.setattr(backup_job.config, "PROJECT_ROOT", root)
    monkeypatch.setattr(backup_job.config, "DB_PATH", "data/ai_workers.sqlite3")
    monkeypatch.setattr(backup_job.config, "CAMAT_EXP_DB_PATH", "data/camat_exp.sqlite3")
    monkeypatch.setattr(backup_job.config, "POLISI_DB_PATH", "data/polisi.sqlite3")
    monkeypatch.setattr(backup_job.config, "TELEGRAM_MONITOR_DB_PATH", "data/telegram_monitor.sqlite3")
    monkeypatch.setattr(backup_job.config, "BACKUP_DIR", "backups")
    monkeypatch.setattr(backup_job.config, "REPORTS_DIR", "reports")
    monkeypatch.setattr(backup_job.config, "BACKUP_ENCRYPTION_KEY", key)
    monkeypatch.setattr(backup_job.config, "DRIVE_ENABLED", False)


def _create_required_databases(root):
    data = root / "data"
    data.mkdir(exist_ok=True)
    for name in ("ai_workers.sqlite3", "camat_exp.sqlite3", "polisi.sqlite3"):
        with sqlite3.connect(data / name) as conn:
            conn.execute("CREATE TABLE sample (value TEXT)")
            conn.execute("INSERT INTO sample VALUES ('ok')")


def test_backup_rejects_report_paths_that_restore_would_reject(tmp_path, monkeypatch):
    _create_required_databases(tmp_path)
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "bad:name.txt").write_text("report", encoding="utf-8")
    _configure_backup_paths(monkeypatch, tmp_path, Fernet.generate_key().decode())

    with pytest.raises(ValueError, match="Unsafe path"):
        backup_job._run_backup()

    assert list((tmp_path / "backups").iterdir()) == []


def test_backup_preflights_entry_count_before_writing_archive(tmp_path, monkeypatch):
    _create_required_databases(tmp_path)
    reports = tmp_path / "reports"
    reports.mkdir()
    for index in range(3):
        (reports / f"report-{index}.txt").write_text("x", encoding="utf-8")
    _configure_backup_paths(monkeypatch, tmp_path, Fernet.generate_key().decode())
    monkeypatch.setattr(backup_job, "_MAX_ARCHIVE_FILES", 5)

    with patch.object(backup_job.zipfile, "ZipFile") as zip_file:
        with pytest.raises(ValueError, match="more files than restore allows"):
            backup_job._run_backup()
        zip_file.assert_not_called()

    assert list((tmp_path / "backups").iterdir()) == []


def test_snapshot_cleans_temp_file_and_source_connection_when_target_open_fails(tmp_path):
    source_path = tmp_path / "source.sqlite3"
    with sqlite3.connect(source_path) as conn:
        conn.execute("CREATE TABLE sample (value TEXT)")
        conn.execute("INSERT INTO sample VALUES ('safe')")

    real_connect = sqlite3.connect
    calls = 0

    def fail_target_open(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated target open failure")
        return real_connect(*args, **kwargs)

    with patch("ai_workers.storage.sqlite3.connect", side_effect=fail_target_open):
        with pytest.raises(OSError, match="target open failure"):
            backup_job.snapshot_sqlite(
                str(source_path), str(tmp_path / "backups"), "test"
            )

    assert list((tmp_path / "backups").glob("test-*.sqlite3")) == []
    with sqlite3.connect(source_path) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT value FROM sample").fetchone()[0] == "safe"
