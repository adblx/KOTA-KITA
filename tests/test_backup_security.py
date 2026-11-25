from pathlib import Path
import io
import json
import sqlite3
import zipfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

from ai_workers.storage import encrypt_file
from ai_workers import backup_job


class BackupSecurityTests(unittest.TestCase):
    def test_missing_key_never_returns_plaintext_path(self):
        with TemporaryDirectory() as temp:
            source = Path(temp) / "backup.sqlite3"
            source.write_bytes(b"private database")
            with self.assertRaisesRegex(RuntimeError, "plaintext backup is blocked"):
                encrypt_file(str(source), "")
            self.assertTrue(source.exists())

    def test_encryption_removes_plaintext_after_encrypted_copy(self):
        with TemporaryDirectory() as temp:
            source = Path(temp) / "backup.sqlite3"
            source.write_bytes(b"private database")
            encrypted = Path(encrypt_file(str(source), Fernet.generate_key().decode()))
            self.assertTrue(encrypted.is_file())
            self.assertTrue(encrypted.name.endswith(".sqlite3.enc"))
            self.assertFalse(source.exists())

    def test_full_backup_contains_both_databases_and_police_state_encrypted(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "data").mkdir()
            (root / "reports").mkdir()
            (root / "violations.json").write_text('{"123": []}', encoding="utf-8")
            (root / "pending_punishments.json").write_text("[]", encoding="utf-8")
            for name in ("ai_workers.sqlite3", "camat_exp.sqlite3", "polisi.sqlite3", "telegram_monitor.sqlite3"):
                db = sqlite3.connect(root / "data" / name)
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('preserved')")
                db.commit()
                db.close()
            (root / "reports" / "daily.txt").write_text("report", encoding="utf-8")

            key = Fernet.generate_key().decode()
            with patch.multiple(
                backup_job.config,
                PROJECT_ROOT=root,
                DB_PATH="data/ai_workers.sqlite3",
                CAMAT_EXP_DB_PATH="data/camat_exp.sqlite3",
                POLISI_DB_PATH="data/polisi.sqlite3",
                TELEGRAM_MONITOR_DB_PATH="data/telegram_monitor.sqlite3",
                BACKUP_DIR="backups",
                REPORTS_DIR="reports",
                BACKUP_ENCRYPTION_KEY=key,
                DRIVE_ENABLED=False,
            ):
                result = backup_job._run_backup()

            self.assertEqual(result["database_count"], 4)
            encrypted_path = root / "backups" / result["backup_file"]
            self.assertTrue(encrypted_path.is_file())
            payload = Fernet(key.encode()).decrypt(encrypted_path.read_bytes())
            with zipfile.ZipFile(io.BytesIO(payload)) as bundle:
                names = set(bundle.namelist())
                self.assertIn("databases/ai_workers.sqlite3", names)
                self.assertIn("databases/camat_exp.sqlite3", names)
                self.assertIn("databases/polisi.sqlite3", names)
                self.assertIn("databases/telegram_monitor.sqlite3", names)
                self.assertIn("state/violations.json", names)
                self.assertIn("state/pending_punishments.json", names)
                self.assertIn("reports/daily.txt", names)
                manifest = json.loads(bundle.read("manifest.json"))
                self.assertEqual(set(manifest["databases"]), {"ai_workers", "camat_exp", "polisi", "telegram_monitor"})
            self.assertEqual(
                sorted(p.suffix for p in (root / "backups").iterdir()),
                [".enc"],
            )
            restored = root / "restored"
            restore_result = backup_job.restore_backup(
                str(encrypted_path), str(restored), key
            )
            self.assertTrue(restore_result["ok"])
            self.assertTrue((restored / "state" / "violations.json").is_file())
            self.assertTrue((restored / "state" / "pending_punishments.json").is_file())
            for name in ("ai_workers", "camat_exp", "polisi", "telegram_monitor"):
                restored_db = restored / "databases" / (name + ".sqlite3")
                with sqlite3.connect(restored_db) as conn:
                    self.assertEqual(
                        conn.execute("PRAGMA integrity_check").fetchone()[0],
                        "ok",
                    )
                    self.assertEqual(
                        conn.execute("SELECT value FROM sample").fetchone()[0],
                        "preserved",
                    )
            with self.assertRaises(FileExistsError):
                backup_job.restore_backup(
                    str(encrypted_path), str(restored), key
                )

    def test_backup_job_fails_before_snapshot_when_key_missing(self):
        with patch.object(backup_job.config, "BACKUP_ENCRYPTION_KEY", ""):
            with patch.object(backup_job, "snapshot_sqlite") as snapshot:
                with self.assertRaisesRegex(RuntimeError, "no backup was created"):
                    backup_job._run_backup()
                snapshot.assert_not_called()


if __name__ == "__main__":
    unittest.main()
