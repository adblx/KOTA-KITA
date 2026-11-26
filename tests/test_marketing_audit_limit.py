import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from bot.marketing import MarketingCog


class MarketingAuditLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_limit_survives_cog_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "marketing.sqlite3"
            guild = SimpleNamespace(id=12345, name="KOTA KITA", member_count=1)
            report = {
                "guild_id": str(guild.id),
                "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }

            first = MarketingCog.__new__(MarketingCog)
            first.db_path = db_path
            first._init_schema()
            first._audit_locks = {}
            first.audit_max_age_seconds = 24 * 60 * 60
            first.ai = SimpleNamespace(last_provider="Google Gemini", last_failures=[])
            first.report_channel_id = 0
            first.build_report = Mock(return_value=report.copy())
            first.analyze_report_with_gemini = AsyncMock(
                return_value={"format": "text", "isi": "Analisis selesai."}
            )

            await first.send_report(guild)
            first.build_report.assert_called_once()

            # A new Cog instance simulates a bot restart using the same SQLite DB.
            second = MarketingCog.__new__(MarketingCog)
            second.db_path = db_path
            second._init_schema()
            second._audit_locks = {}
            second.audit_max_age_seconds = 24 * 60 * 60
            second.ai = SimpleNamespace(last_provider=None, last_failures=[])
            second.report_channel_id = 0
            second.build_report = Mock(side_effect=AssertionError("audit must be blocked"))
            second.analyze_report_with_gemini = AsyncMock()

            result = await second.send_report(guild)

            self.assertEqual(
                result["marketing_status_report"]["status"],
                "AUDIT_COOLDOWN",
            )
            second.build_report.assert_not_called()
            second.analyze_report_with_gemini.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
