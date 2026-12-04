import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, patch

from telegram_monitor import MonitorStore, TelegramMonitor, check_id_from_ping_url
from ai_workers.healthchecks import heartbeat_interval, ping_url_for


class TelegramMonitorTests(unittest.TestCase):
    def test_extracts_healthchecks_id(self):
        self.assertEqual(
            check_id_from_ping_url("https://hc-ping.com/abc-123", "PING_URL"),
            "abc-123",
        )

    def test_rejects_non_healthchecks_ping_url(self):
        with self.assertRaises(RuntimeError):
            check_id_from_ping_url("http://example.com/abc", "PING_URL")

    def test_status_history_only_records_changes(self):
        with TemporaryDirectory() as temp:
            store = MonitorStore(Path(temp) / "monitor.sqlite3")
            self.assertIsNone(store.update_status("Pak Polisi", "up", "2026-11-25T00:00:00Z"))
            self.assertEqual(store.update_status("Pak Polisi", "up", "2026-11-25T00:01:00Z"), "up")
            self.assertEqual(store.update_status("Pak Polisi", "down", None), "up")
            history = store.get_history(10)
            self.assertEqual(len(history), 2)
            self.assertEqual(history[0]["new_status"], "down")

    def test_telegram_offset_persists(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / "monitor.sqlite3"
            store = MonitorStore(path)
            self.assertIsNone(store.get_offset())
            store.set_offset(12345)
            self.assertEqual(MonitorStore(path).get_offset(), 12345)

    def test_database_permissions_are_private(self):
        if os.name != "posix":
            self.skipTest("POSIX file permissions")
        with TemporaryDirectory() as temp:
            path = Path(temp) / "monitor.sqlite3"
            MonitorStore(path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class HealthchecksApiMatchingTests(unittest.IsolatedAsyncioTestCase):
    async def test_ignores_ambiguous_healthchecks_names(self):
        with TemporaryDirectory() as temp:
            settings = {
                "db_path": Path(temp) / "monitor.sqlite3",
                "api_key": "read-only-key",
                "checks": {"Pak Polisi": "Polisi Check", "Pak Camat": "Camat Check"},
            }
            monitor = TelegramMonitor(settings)
            monitor.api_json = AsyncMock(return_value={
                "checks": [
                    {"name": "Polisi Check", "status": "up"},
                    {"name": "Camat Check", "status": "down"},
                    {"name": "Camat Check", "status": "up"},
                ]
            })
            matched = await monitor.fetch_checks()
            self.assertEqual(matched["Pak Polisi"]["status"], "up")
            self.assertNotIn("Pak Camat", matched)


class MissingHealthchecksTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_check_is_recorded_as_unknown_and_alerted_once(self):
        with TemporaryDirectory() as temp:
            settings = {
                "db_path": Path(temp) / "monitor.sqlite3",
                "api_key": "read-only-key",
                "checks": {"Pak Polisi": "Polisi Check"},
            }
            monitor = TelegramMonitor(settings)
            monitor.api_json = AsyncMock(return_value={"checks": []})
            monitor.send_alert = AsyncMock()

            await monitor.monitor_once()
            await monitor.monitor_once()

            status = monitor.store.get_status("Pak Polisi")
            self.assertEqual(status["status"], "unknown")
            self.assertEqual(monitor.send_alert.await_count, 1)
            self.assertIn("CHECK TIDAK TERSEDIA", monitor.send_alert.await_args.args[0])

    async def test_up_after_unknown_notifies_check_recovery(self):
        with TemporaryDirectory() as temp:
            settings = {
                "db_path": Path(temp) / "monitor.sqlite3",
                "api_key": "read-only-key",
                "checks": {"Pak Polisi": "Polisi Check"},
            }
            monitor = TelegramMonitor(settings)
            monitor.api_json = AsyncMock(return_value={
                "checks": [{"name": "Polisi Check", "status": "up"}]
            })
            monitor.send_alert = AsyncMock()
            monitor.store.update_status("Pak Polisi", "unknown", None)

            await monitor.monitor_once()

            self.assertEqual(monitor.store.get_status("Pak Polisi")["status"], "up")
            self.assertEqual(monitor.send_alert.await_count, 1)
            self.assertIn("CHECK KEMBALI TERDETEKSI", monitor.send_alert.await_args.args[0])


class HealthcheckHeartbeatTests(unittest.TestCase):
    def test_ping_url_uses_the_named_bot_setting(self):
        with patch.dict(os.environ, {"HEALTHCHECKS_PING_POLISI_URL": "https://hc-ping.com/test", "HEALTHCHECKS_PING_KOTAFM_URL": "https://hc-ping.com/kotafm"}):
            self.assertEqual(ping_url_for("Pak Polisi"), "https://hc-ping.com/test")
            self.assertEqual(ping_url_for("KOTA FM"), "https://hc-ping.com/kotafm")
            self.assertEqual(ping_url_for("Pak Camat"), "")

    def test_heartbeat_interval_is_bounded(self):
        with patch.dict(os.environ, {"HEALTHCHECKS_INTERVAL_SECONDS": "1"}):
            self.assertEqual(heartbeat_interval(), 15)
        with patch.dict(os.environ, {"HEALTHCHECKS_INTERVAL_SECONDS": "9999"}):
            self.assertEqual(heartbeat_interval(), 300)
        with patch.dict(os.environ, {"HEALTHCHECKS_INTERVAL_SECONDS": "bad"}):
            self.assertEqual(heartbeat_interval(), 60)




class TelegramUpdateProcessingTests(unittest.IsolatedAsyncioTestCase):
    async def test_riwayat_command_alias_returns_status_history(self):
        with TemporaryDirectory() as temp:
            monitor = TelegramMonitor({
                "db_path": Path(temp) / "monitor.sqlite3",
                "owner_id": 1,
                "chat_id": 2,
                "checks": {},
            })
            monitor.store.update_status("Pak Polisi", "up", "2026-11-25T00:00:00Z")
            monitor.store.update_status("Pak Polisi", "down", None)
            monitor.telegram = AsyncMock()

            await monitor.handle_update({
                "message": {
                    "from": {"id": 1},
                    "chat": {"id": 2},
                    "text": "/riwayat 5",
                }
            })

            monitor.telegram.assert_awaited_once()
            self.assertIn("Pak Polisi", monitor.telegram.await_args.args[1]["text"])
            self.assertIn("DOWN", monitor.telegram.await_args.args[1]["text"])

    async def test_offset_is_not_advanced_when_handler_fails(self):
        with TemporaryDirectory() as temp:
            monitor = TelegramMonitor({
                "db_path": Path(temp) / "monitor.sqlite3",
                "owner_id": 1,
                "chat_id": 2,
                "checks": {},
            })
            monitor.offset = 40
            monitor.handle_update = AsyncMock(side_effect=RuntimeError("send failed"))

            with self.assertRaisesRegex(RuntimeError, "send failed"):
                await monitor.process_updates([{"update_id": 40}])

            self.assertEqual(monitor.offset, 40)
            self.assertEqual(monitor.store.get_offset(), None)

    async def test_offset_is_persisted_after_handler_succeeds(self):
        with TemporaryDirectory() as temp:
            monitor = TelegramMonitor({
                "db_path": Path(temp) / "monitor.sqlite3",
                "owner_id": 1,
                "chat_id": 2,
                "checks": {},
            })
            monitor.offset = 40
            monitor.handle_update = AsyncMock()

            await monitor.process_updates([{"update_id": 40}])

            self.assertEqual(monitor.offset, 41)
            self.assertEqual(monitor.store.get_offset(), 41)
            monitor.handle_update.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
