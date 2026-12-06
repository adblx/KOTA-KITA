from pathlib import Path
import io
import json
import os
import sqlite3
import zipfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

from ai_workers.storage import (
    decrypt_file_streaming, encrypt_file, encrypt_file_streaming,
    is_sensitive_file, prune_old_files, snapshot_sqlite
)
from ai_workers import backup_job, drive_backup


class BackupSecurityTests(unittest.TestCase):
    def test_common_token_and_oauth_files_are_excluded(self):
        names = (
            "token.json",
            "token-prod.json",
            "bot_token.txt",
            "discord-token.json",
            "telegram_token.json",
            "oauth.json",
            "service_account_key.json",
            "client_secret.json",
            "google_credentials.json",
            "private-key.pem",
        )
        for name in names:
            with self.subTest(name=name):
                self.assertTrue(is_sensitive_file(Path(name)))

        for name in ("daily-report.txt", "community-summary.md"):
            with self.subTest(name=name):
                self.assertFalse(is_sensitive_file(Path(name)))

        for name in (
            "reports/credentials/export.txt",
            "reports/private-keys/archive.txt",
        ):
            with self.subTest(name=name):
                self.assertTrue(is_sensitive_file(Path(name)))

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
            self.assertEqual(encrypted.stat().st_mode & 0o777, 0o600)

    def test_streaming_encryption_round_trip_and_authentication(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "backup.zip"
            original = os.urandom(3 * 1024 * 1024 + 123)
            source.write_bytes(original)
            key = Fernet.generate_key().decode()
            encrypted = Path(encrypt_file_streaming(str(source), key))
            self.assertFalse(source.exists())
            restored = root / "restored.zip"
            decrypt_file_streaming(str(encrypted), key, str(restored))
            self.assertEqual(restored.read_bytes(), original)

            tampered = root / "tampered.enc"
            damaged = bytearray(encrypted.read_bytes())
            damaged[len(damaged) // 2] ^= 1
            tampered.write_bytes(damaged)
            failed_output = root / "failed.zip"
            with self.assertRaises(Exception):
                decrypt_file_streaming(str(tampered), key, str(failed_output))
            self.assertFalse(failed_output.exists())

    def test_streaming_drive_upload_does_not_read_whole_file(self):
        from unittest.mock import Mock

        with TemporaryDirectory() as temp:
            source = Path(temp) / "backup.zip.enc"
            content = os.urandom(2 * 1024 * 1024 + 19)
            source.write_bytes(content)
            initiated = Mock()
            initiated.ok = True
            initiated.headers = {"Location": "https://upload.example.invalid/session"}
            uploaded = Mock()
            uploaded.ok = True
            uploaded.json.return_value = {"id": "drive-file-id"}
            remote = Mock()
            remote.iter_content.return_value = [content]
            captured = {}

            def put(url, **kwargs):
                captured["url"] = url
                captured["headers"] = kwargs["headers"]
                captured["data_type"] = type(kwargs["data"]).__name__
                captured["uploaded_bytes"] = kwargs["data"].read()
                return uploaded

            with (
                patch.object(drive_backup.config, "DRIVE_ENABLED", True),
                patch.object(drive_backup, "_access_token", return_value="access"),
                patch.object(drive_backup, "ensure_backup_folders", return_value={"DATABASE_UTAMA": "folder"}),
                patch.object(drive_backup.requests, "post", return_value=initiated) as post,
                patch.object(drive_backup.requests, "put", side_effect=put) as put_mock,
                patch.object(drive_backup.requests, "get", return_value=remote) as get,
            ):
                result = drive_backup.upload_file(str(source))

            self.assertEqual(result["id"], "drive-file-id")
            self.assertEqual(captured["uploaded_bytes"], content)
            self.assertEqual(captured["headers"]["Content-Length"], str(len(content)))
            self.assertEqual(captured["data_type"], "BufferedReader")
            self.assertEqual(post.call_args.kwargs["params"]["supportsAllDrives"], "true")
            self.assertEqual(put_mock.call_args.args[0], "https://upload.example.invalid/session")
            self.assertTrue(result["verified"])
            self.assertEqual(get.call_args.kwargs["params"]["alt"], "media")

    def test_drive_backup_listing_supports_shared_drives(self):
        from unittest.mock import Mock

        response = Mock()
        response.json.return_value = {"files": [{"id": "backup-id"}]}
        with (
            patch.object(drive_backup, "_access_token", return_value="access"),
            patch.object(
                drive_backup, "ensure_backup_folders",
                return_value={"DATABASE_UTAMA": "folder-id"},
            ),
            patch.object(drive_backup.requests, "get", return_value=response) as get,
        ):
            files = drive_backup.list_backups()

        self.assertEqual(files, [{"id": "backup-id"}])
        params = get.call_args.kwargs["params"]
        self.assertEqual(params["supportsAllDrives"], "true")
        self.assertEqual(params["includeItemsFromAllDrives"], "true")

    def test_snapshot_names_are_unique_and_integrity_checked(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "source.sqlite3"
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE sample (value TEXT)")
                conn.execute("INSERT INTO sample VALUES ('safe')")
            first = Path(snapshot_sqlite(str(database), str(root), "ai_workers"))
            second = Path(snapshot_sqlite(str(database), str(root), "ai_workers"))
            self.assertNotEqual(first, second)
            self.assertEqual(first.stat().st_mode & 0o777, 0o600)
            for snapshot in (first, second):
                with sqlite3.connect(snapshot) as conn:
                    self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_snapshot_rejects_symlinked_database(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            database = root / "real.sqlite3"
            with sqlite3.connect(database) as conn:
                conn.execute("CREATE TABLE sample (value TEXT)")
            link = root / "linked.sqlite3"
            try:
                link.symlink_to(database)
            except OSError:
                self.skipTest("Symlinks are unavailable in this environment")
            with self.assertRaisesRegex(RuntimeError, "must not be a symlink"):
                snapshot_sqlite(str(link), str(root / "snapshots"))

    def test_backup_rejects_symlinked_destination_directory(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            outside = root / "outside"
            outside.mkdir()
            (root / "backups").symlink_to(outside, target_is_directory=True)
            key = Fernet.generate_key().decode()
            with patch.multiple(
                backup_job.config,
                PROJECT_ROOT=root,
                BACKUP_DIR="backups",
                BACKUP_ENCRYPTION_KEY=key,
            ):
                with patch.object(backup_job, "snapshot_sqlite") as snapshot:
                    with self.assertRaisesRegex(RuntimeError, "must not be a symlink"):
                        backup_job._run_backup()
                    snapshot.assert_not_called()
            self.assertEqual(list(outside.iterdir()), [])

    def test_retention_only_deletes_old_kota_kita_encrypted_backups(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            keep = root / "kota-kita-full-new.zip.enc"
            old = root / "kota-kita-full-old.zip.enc"
            unrelated = root / "important.txt"
            snapshot = root / "polisi-older.sqlite3"
            for path in (keep, old, unrelated, snapshot):
                path.write_text("preserve", encoding="utf-8")
            os.utime(keep, (30, 30))
            os.utime(old, (10, 10))
            prune_old_files(str(root), keep=1)
            self.assertTrue(keep.exists())
            self.assertFalse(old.exists())
            self.assertTrue(unrelated.exists())
            self.assertTrue(snapshot.exists())

    def test_full_backup_contains_databases_and_state_encrypted(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "data").mkdir()
            (root / "reports").mkdir()
            (root / "json").mkdir()
            (root / "json" / "violations.json").write_text('{"123": []}', encoding="utf-8")
            (root / "json" / "pending_punishments.json").write_text("[]", encoding="utf-8")
            outside = root / "outside-secret.txt"
            outside.write_text("do not archive", encoding="utf-8")
            for name in (
                "ai_workers.sqlite3", "camat_exp.sqlite3", "polisi.sqlite3",
                "telegram_monitor.sqlite3",
            ):
                db = sqlite3.connect(root / "data" / name)
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('preserved')")
                db.commit()
                db.close()
            (root / "reports" / "daily.txt").write_text("report", encoding="utf-8")
            (root / "reports" / "service-account.json").write_text("secret", encoding="utf-8")
            (root / "reports" / "client.p12").write_text("private key", encoding="utf-8")
            (root / "reports" / ".env.production").write_text("private", encoding="utf-8")
            try:
                (root / "reports" / "external.txt").symlink_to(outside)
            except OSError:
                self.skipTest("Symlinks are unavailable in this environment")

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
            decrypted = root / "decrypted-test.zip"
            decrypt_file_streaming(str(encrypted_path), key, str(decrypted))
            with zipfile.ZipFile(decrypted) as bundle:
                names = set(bundle.namelist())
                self.assertIn("databases/ai_workers.sqlite3", names)
                self.assertIn("databases/camat_exp.sqlite3", names)
                self.assertIn("databases/polisi.sqlite3", names)
                self.assertIn("databases/telegram_monitor.sqlite3", names)
                self.assertIn("state/violations.json", names)
                self.assertIn("state/pending_punishments.json", names)
                self.assertIn("reports/daily.txt", names)
                self.assertNotIn("reports/external.txt", names)
                self.assertNotIn("reports/service-account.json", names)
                self.assertNotIn("reports/client.p12", names)
                self.assertNotIn("reports/.env.production", names)
                manifest = json.loads(bundle.read("manifest.json"))
                self.assertTrue(manifest["reports_included"])
                self.assertEqual(
                    set(manifest["databases"]),
                    {"ai_workers", "camat_exp", "polisi", "telegram_monitor"},
                )
            self.assertEqual(
                sorted(p.suffix for p in (root / "backups").iterdir()),
                [".enc"],
            )
            decrypted.unlink()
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
                backup_job.restore_backup(str(encrypted_path), str(restored), key)

    def test_drive_failure_keeps_local_encrypted_backup_and_applies_retention(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data"
            data.mkdir()
            (root / "reports").mkdir()
            for name in ("ai_workers.sqlite3", "camat_exp.sqlite3", "polisi.sqlite3"):
                with sqlite3.connect(data / name) as conn:
                    conn.execute("CREATE TABLE sample (value TEXT)")
                    conn.execute("INSERT INTO sample VALUES ('preserved')")
            backups = root / "backups"
            backups.mkdir()
            for index in range(3):
                old = backups / f"kota-kita-full-old-{index}.zip.enc"
                old.write_bytes(b"old encrypted backup")
                os.utime(old, (index + 1, index + 1))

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
                DRIVE_ENABLED=True,
            ):
                with patch.object(
                    backup_job, "upload_file", side_effect=RuntimeError("Drive unavailable")
                ):
                    with self.assertRaisesRegex(RuntimeError, "Drive unavailable"):
                        backup_job._run_backup()

            remaining = list(backups.glob("kota-kita-full-*.zip.enc"))
            self.assertEqual(len(remaining), 3)
            newest = max(remaining, key=lambda path: path.stat().st_mtime)
            decrypt_file_streaming(
                str(newest), key, str(root / "verified-drive-failure.zip")
            )

    def test_restore_keeps_compatibility_with_legacy_fernet_backups(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            key = Fernet.generate_key().decode()
            archive = io.BytesIO()
            manifest = {
                "format_version": 1,
                "databases": ["ai_workers", "camat_exp", "polisi"],
                "state_files": [],
                "reports_included": False,
            }
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("manifest.json", json.dumps(manifest))
                for label in ("ai_workers", "camat_exp", "polisi"):
                    database = root / f"{label}.sqlite3"
                    with sqlite3.connect(database) as conn:
                        conn.execute("CREATE TABLE sample (value TEXT)")
                        conn.execute("INSERT INTO sample VALUES ('legacy')")
                    bundle.write(database, f"databases/{label}.sqlite3")
            encrypted = root / "legacy.zip.enc"
            encrypted.write_bytes(Fernet(key.encode()).encrypt(archive.getvalue()))
            result = backup_job.restore_backup(
                str(encrypted), str(root / "restored"), key
            )
            self.assertTrue(result["ok"])
            with sqlite3.connect(root / "restored" / "databases" / "ai_workers.sqlite3") as conn:
                self.assertEqual(
                    conn.execute("SELECT value FROM sample").fetchone()[0],
                    "legacy",
                )

    def test_restore_rejects_symlinked_destination(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            outside = root / "outside"
            outside.mkdir()
            destination = root / "restore-link"
            try:
                destination.symlink_to(outside, target_is_directory=True)
            except OSError:
                self.skipTest("Symlinks are unavailable in this environment")

            with self.assertRaisesRegex(ValueError, "must not be a symlink"):
                backup_job.restore_backup(
                    str(root / "unused.zip.enc"),
                    str(destination),
                    Fernet.generate_key().decode(),
                )
            self.assertEqual(list(outside.iterdir()), [])

    def test_restore_rejects_path_traversal_without_writing_outside_staging(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            key = Fernet.generate_key().decode()
            archive = io.BytesIO()
            manifest = {
                "format_version": 1,
                "databases": ["ai_workers", "camat_exp", "polisi"],
                "state_files": [],
                "reports_included": False,
            }
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("manifest.json", json.dumps(manifest))
                bundle.writestr("../escape.txt", "unsafe")
            encrypted = root / "malicious.zip.enc"
            encrypted.write_bytes(Fernet(key.encode()).encrypt(archive.getvalue()))
            with self.assertRaisesRegex(ValueError, "Unsafe path"):
                backup_job.restore_backup(
                    str(encrypted), str(root / "restore"), key
                )
            self.assertFalse((root / "escape.txt").exists())
            self.assertFalse((root / "restore").exists())

    def test_drive_restore_never_uses_remote_filename_as_local_path(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            key = Fernet.generate_key().decode()
            candidates = [
                {"id": "drive-id", "name": "../../escaped.zip.enc", "createdTime": "2026-11-26T00:00:00Z"}
            ]
            with (
                patch.multiple(
                    backup_job.config,
                    PROJECT_ROOT=root,
                    DRIVE_ENABLED=True,
                    BACKUP_ENCRYPTION_KEY=key,
                ),
                patch.object(backup_job, "list_backups", side_effect=[candidates, []]),
                patch.object(backup_job, "download_file", side_effect=RuntimeError("stop after path check")) as download,
            ):
                with self.assertRaisesRegex(RuntimeError, "No valid Google Drive backup"):
                    backup_job.restore_latest_drive_backup(str(root / "restore"))

            local_target = Path(download.call_args.args[1])
            self.assertEqual(local_target.name, "candidate-0.zip.enc")
            self.assertEqual(local_target.parent.parent, root)
            self.assertFalse((root.parent / "escaped.zip.enc").exists())

    def test_backup_job_fails_before_snapshot_when_key_missing(self):
        with patch.object(backup_job.config, "BACKUP_ENCRYPTION_KEY", ""):
            with patch.object(backup_job, "snapshot_sqlite") as snapshot:
                with self.assertRaisesRegex(RuntimeError, "no backup was created"):
                    backup_job._run_backup()
                snapshot.assert_not_called()


if __name__ == "__main__":
    unittest.main()
