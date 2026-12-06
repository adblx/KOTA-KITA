from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bot.telegram_monitor import TelegramMonitor


class HealthchecksReadOnlyApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_matches_read_only_checks_by_name(self):
        with TemporaryDirectory() as temp:
            monitor = TelegramMonitor({
                "db_path": Path(temp) / "monitor.sqlite3",
                "api_key": "read-only-key",
                "checks": {
                    "Pak Polisi": "Pak Polisi",
                    "Pak Camat": "Pak Camat",
                },
            })

            async def fake_api(url, *, headers=None, payload=None):
                self.assertEqual(headers, {"X-Api-Key": "read-only-key"})
                return {
                    "checks": [
                        {"name": "Pak Polisi", "status": "up"},
                    ]
                }

            monitor.api_json = fake_api
            checks = await monitor.fetch_checks()

            self.assertEqual(checks["Pak Polisi"]["status"], "up")
            self.assertNotIn("Pak Camat", checks)


if __name__ == "__main__":
    unittest.main()
