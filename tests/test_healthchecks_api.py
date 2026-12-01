from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from telegram_monitor import TelegramMonitor


class HealthchecksReadOnlyApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_fetches_read_only_checks_by_id(self):
        with TemporaryDirectory() as temp:
            monitor = TelegramMonitor({
                "db_path": Path(temp) / "monitor.sqlite3",
                "api_key": "read-only-key",
                "checks": {"Pak Polisi": "Pak Polisi", "Pak Camat": "Pak Camat"},
                "check_ids": {"Pak Polisi": "polisi-id", "Pak Camat": "camat-id"},
            })
            calls = []

            async def fake_api(url, *, headers=None, payload=None):
                calls.append(url)
                self.assertEqual(headers, {"X-Api-Key": "read-only-key"})
                if url.endswith("/polisi-id"):
                    return {"status": "up"}
                raise RuntimeError("HTTP 404: not found")

            monitor.api_json = fake_api
            checks = await monitor.fetch_checks()
            self.assertEqual(checks["Pak Polisi"]["status"], "up")
            self.assertNotIn("Pak Camat", checks)
            self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
