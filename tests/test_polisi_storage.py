import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_workers import polisi_storage


class PolisiStorageTests(unittest.TestCase):
    def test_legacy_json_migrates_once_and_is_preserved(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "data" / "polisi.sqlite3"
            violations_file = root / "violations.json"
            pending_file = root / "pending_punishments.json"
            legacy_violations = {
                "123": [{"reason": "spam", "points": 2, "timestamp": 1234.5}]
            }
            legacy_pending = [{
                "guild_id": 10, "user_id": 123, "action": "unban",
                "role_id": None, "expires_at": 5678.0,
            }]
            violations_file.write_text(json.dumps(legacy_violations), encoding="utf-8")
            pending_file.write_text(json.dumps(legacy_pending), encoding="utf-8")

            loaded = polisi_storage.load_state(db, violations_file, pending_file)
            self.assertEqual(loaded, (legacy_violations, legacy_pending))
            import os
            if os.name == "posix":
                self.assertEqual(db.stat().st_mode & 0o777, 0o600)

            polisi_storage.save_violations(db, {})
            polisi_storage.save_pending(db, [])
            loaded_again = polisi_storage.load_state(db, violations_file, pending_file)
            self.assertEqual(loaded_again, ({}, []))
            self.assertTrue(violations_file.is_file())
            self.assertTrue(pending_file.is_file())

            with sqlite3.connect(db) as conn:
                marker = conn.execute(
                    "SELECT value FROM police_meta WHERE key='legacy_json_migrated'"
                ).fetchone()
            self.assertEqual(marker[0], "1")

    def test_existing_sqlite_state_is_not_overwritten_without_marker(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "polisi.sqlite3"
            violations_file = root / "violations.json"
            pending_file = root / "pending_punishments.json"
            sqlite_violations = {
                "456": [{"reason": "new record", "points": 4, "timestamp": 9876.5}]
            }
            legacy_violations = {
                "123": [{"reason": "stale record", "points": 1, "timestamp": 1234.5}]
            }
            legacy_pending = [{
                "guild_id": 10, "user_id": 123, "action": "unban",
                "role_id": None, "expires_at": 5678.0,
            }]
            violations_file.write_text(json.dumps(legacy_violations), encoding="utf-8")
            pending_file.write_text(json.dumps(legacy_pending), encoding="utf-8")

            with sqlite3.connect(db) as conn:
                conn.execute(
                    "CREATE TABLE police_state "
                    "(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                conn.execute(
                    "INSERT INTO police_state(key, value) VALUES(?, ?)",
                    ("violations", json.dumps(sqlite_violations)),
                )

            loaded = polisi_storage.load_state(db, violations_file, pending_file)
            self.assertEqual(loaded, (sqlite_violations, []))
            self.assertTrue(violations_file.is_file())
            self.assertTrue(pending_file.is_file())

            with sqlite3.connect(db) as conn:
                marker = conn.execute(
                    "SELECT value FROM police_meta WHERE key='legacy_json_migrated'"
                ).fetchone()
            self.assertEqual(marker[0], "1")

    def test_malformed_legacy_data_fails_without_marking_migration(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "polisi.sqlite3"
            violations_file = root / "violations.json"
            pending_file = root / "pending_punishments.json"
            violations_file.write_text('{"123":[{"points":"bad"}]}', encoding="utf-8")
            pending_file.write_text("[]", encoding="utf-8")

            with self.assertRaises(ValueError):
                polisi_storage.load_state(db, violations_file, pending_file)

            with sqlite3.connect(db) as conn:
                marker = conn.execute(
                    "SELECT value FROM police_meta WHERE key='legacy_json_migrated'"
                ).fetchone()
            self.assertIsNone(marker)

    def test_missing_legacy_files_do_not_mark_migration_complete(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "polisi.sqlite3"
            violations_file = root / "violations.json"
            pending_file = root / "pending_punishments.json"

            self.assertEqual(
                polisi_storage.load_state(db, violations_file, pending_file),
                ({}, []),
            )
            with sqlite3.connect(db) as conn:
                marker = conn.execute(
                    "SELECT value FROM police_meta WHERE key='legacy_json_migrated'"
                ).fetchone()
            self.assertIsNone(marker)

            legacy = {"789": [{"reason": "restored", "points": 1, "timestamp": 10.0}]}
            violations_file.write_text(json.dumps(legacy), encoding="utf-8")
            pending_file.write_text("[]", encoding="utf-8")
            self.assertEqual(
                polisi_storage.load_state(db, violations_file, pending_file),
                (legacy, []),
            )

    def test_saves_are_readable_and_validated(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "polisi.sqlite3"
            polisi_storage.load_state(db, root / "missing.json", root / "missing-pending.json")
            violations = {"123": [{"reason": "test", "points": 1, "timestamp": 100.0}]}
            polisi_storage.save_violations(db, violations)
            polisi_storage.save_pending(db, [])
            self.assertEqual(
                polisi_storage.load_state(db, root / "missing.json", root / "missing-pending.json"),
                (violations, []),
            )
            with self.assertRaises(ValueError):
                polisi_storage.save_pending(db, [{"action": "delete"}])


if __name__ == "__main__":
    unittest.main()
