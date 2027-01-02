import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import control_center_api as api
from ai_workers import app_approvals, daily_post
from ai_workers.config import Settings
from ai_workers.database import Database

RSS = """<rss><channel><item><title>Update Free Fire &amp; bonus</title>
<link>https://contoh.com/ff</link><pubDate>Sat, 02 Jan 2027</pubDate></item></channel></rss>"""


class DailyPostTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp())
        for patcher in (
            mock.patch.object(api, "DB_PATH", folder / "cc.sqlite3"),
            mock.patch.dict(os.environ, {"DISCORD_OWNER_ID": "1", "AI_WORKER_DB_PATH": str(folder / "ai.sqlite3"),
                                         "MARKETING_PUBLISH_CHANNEL_ID": "123456789012345678"}),
            mock.patch("ai_workers.daily_post.InferenceClient"),
        ):
            value = patcher.start()
            self.addCleanup(patcher.stop)
        value.return_value.chat = mock.AsyncMock(return_value="Halo warga, ada kabar baru dari game favorit kita hari ini!")
        self.client = value
        api._init_db()
        self.db = Database(Settings.from_env().database_path)

    def pending(self):
        return [self.db.get_approval(i) for i in self.db.list_pending_approvals()]

    async def test_one_post_per_day_waits_for_approval(self):
        now = datetime(2027, 1, 2, 10, 0, tzinfo=daily_post.WITA)
        with mock.patch.object(daily_post, "fetch_news", mock.AsyncMock(return_value=daily_post.parse_news(RSS))):
            await daily_post.run_if_due(now.replace(hour=8))
            self.assertEqual(self.pending(), [])
            await daily_post.run_if_due(now)
            await daily_post.run_if_due(now.replace(hour=12))
        rows = self.pending()
        self.assertEqual(len(rows), 1)
        draft = app_approvals.find_draft(rows[0]["title"], rows[0]["description"])
        self.assertIn("https://contoh.com/ff", draft)

    async def test_holiday_and_auto_publish(self):
        values = {**daily_post.settings_values(), "auto": True}
        await daily_post.create_post(values, datetime(2027, 8, 17, 9, 0, tzinfo=daily_post.WITA))
        task = self.db.claim_approved_task(worker="Marketing")
        self.assertIn("Kemerdekaan", task["title"])
        self.assertIsNotNone(app_approvals.find_draft(task["title"], task["description"]))

    async def test_failure_is_logged_and_retried_three_times(self):
        self.client.return_value.chat.side_effect = RuntimeError("kuota habis")
        now = datetime(2027, 8, 17, 10, 0, tzinfo=daily_post.WITA)
        for _ in range(5):
            await daily_post.run_if_due(now)
        with api._db() as con:
            rows = con.execute("SELECT message FROM cc_notifications WHERE code='DAILY_POST_FAILED'").fetchall()
        self.assertEqual(len(rows), 3)
        self.assertIn("kuota habis", rows[0]["message"])


class ManagerSendTest(unittest.TestCase):
    def test_owner_text_is_published_exactly(self):
        folder = Path(tempfile.mkdtemp())
        with mock.patch.object(api, "DB_PATH", folder / "cc.sqlite3"), \
                mock.patch.dict(os.environ, {"DISCORD_OWNER_ID": "1", "AI_WORKER_DB_PATH": str(folder / "ai.sqlite3")}), \
                mock.patch.object(api, "_current_account", return_value={"role": "Owner"}):
            api._init_db()
            api.publish_channels([{"id": "111111111111111111", "name": "info", "category": ""}], "222")
            text = "Halo semua!\n\nBesok ada mabar."
            response = api.app.test_client().post(
                "/api/v1/manager/send", json={"channel_id": "111111111111111111", "text": text})
            self.assertEqual(response.status_code, 200, response.get_json())
            task = Database(Settings.from_env().database_path).claim_approved_task(worker="Marketing")
            self.assertEqual(task["needs_approval"], 0)
            self.assertIn("DIRECT_OWNER_GUILD_ID=222", task["description"])
            self.assertEqual(app_approvals.find_draft(task["title"], task["description"]), text)
