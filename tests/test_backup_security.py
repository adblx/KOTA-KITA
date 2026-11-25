from pathlib import Path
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

    def test_backup_job_fails_before_snapshot_when_key_missing(self):
        with patch.object(backup_job.config, "BACKUP_ENCRYPTION_KEY", ""):
            with patch.object(backup_job, "snapshot_sqlite") as snapshot:
                with self.assertRaisesRegex(RuntimeError, "no backup was created"):
                    backup_job._run_backup()
                snapshot.assert_not_called()


if __name__ == "__main__":
    unittest.main()
