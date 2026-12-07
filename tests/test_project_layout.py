from pathlib import Path
import unittest

from bot import telegram_monitor

ROOT = Path(__file__).resolve().parents[1]


class ProjectLayoutTests(unittest.TestCase):
    def test_telegram_monitor_uses_project_root_after_move(self):
        self.assertEqual(telegram_monitor.ROOT, ROOT)
        self.assertEqual(telegram_monitor.DB_PATH.parent, ROOT / "data")

    def test_runtime_state_is_not_committed_and_diagnostic_scripts_are_in_expected_folders(self):
        for path in (
            ROOT / "json" / "violations.example.json",
            ROOT / "json" / "pending_punishments.example.json",
            ROOT / "db" / "check_database.py",
            ROOT / "db" / "check_db_details.py",
            ROOT / "db" / "check_db_queries.py",
            ROOT / "db" / "verify_recovered_db.py",
            ROOT / "bot" / "telegram_monitor.py",
        ):
            self.assertTrue(path.is_file(), str(path))

        self.assertFalse((ROOT / "json" / "violations.json").exists())
        self.assertFalse((ROOT / "json" / "pending_punishments.json").exists())


if __name__ == "__main__":
    unittest.main()
