from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import os
from unittest.mock import patch

from ai_workers import rank


class RankDatabaseTests(unittest.TestCase):
    def test_exp_database_uses_wal_and_busy_timeout(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "exp.sqlite3"
            with patch.object(rank, "EXP_DB", path):
                rank.init_exp_database()
                with rank.get_exp_connection() as conn:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                    timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
                self.assertEqual(timeout, 15000)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_concurrent_point_awards_are_not_lost(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "exp.sqlite3"
            with patch.object(rank, "EXP_DB", path):
                rank.init_exp_database()
                with ThreadPoolExecutor(max_workers=8) as pool:
                    list(pool.map(
                        lambda _: rank.add_member_points(1, 2, "chat", 1),
                        range(80),
                    ))
                self.assertEqual(rank.get_member_points(1, 2), (80, 0))

    def test_ktp_uses_the_same_wal_database_connection(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "exp.sqlite3"
            with patch.object(rank, "EXP_DB", path):
                rank.init_exp_database()
                from ai_workers import camat_ktp
                camat_ktp.init_ktp_database()
                camat_ktp.save_ktp_profile(
                    1, 2, "Warga", "Deskripsi", [], []
                )
                profile = camat_ktp.get_ktp_profile(1, 2)
                with rank.get_exp_connection() as conn:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
                self.assertEqual(profile["description"], "Deskripsi")
                self.assertEqual(profile["family"], [])

    def test_unknown_track_and_negative_amount_are_rejected(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "exp.sqlite3"
            with patch.object(rank, "EXP_DB", path):
                rank.init_exp_database()
                with self.assertRaises(ValueError):
                    rank.add_member_points(1, 2, "admin", 1)
                with self.assertRaises(ValueError):
                    rank.add_member_points(1, 2, "chat", -1)


if __name__ == "__main__":
    unittest.main()
