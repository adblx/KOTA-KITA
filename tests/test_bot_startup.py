import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class BotStartupSmokeTests(unittest.TestCase):
    def test_kotafm_can_be_selected_without_other_discord_bots(self):
        import main
        self.assertEqual(main.select_bot_labels(True, {"kotafm"}), ("KOTA FM",))
        self.assertEqual(len(main.select_bot_labels(False, set())), 5)

    def test_all_five_bots_import_and_complete_setup_without_discord_login(self):
        script = r"""
import asyncio
import main

async def run():
    labels = ("Pak Polisi", "Pak Camat", "AI Manager", "AI Marketing", "KOTA FM")
    clients = {}
    modules = {}
    try:
        for label in labels:
            client, token, module = main.create_bot(label)
            clients[label] = client
            modules[label] = module

        # Production starts all five clients concurrently; exercise shared DB setup that way.
        await asyncio.gather(
            modules["Pak Camat"].bot.setup_hook(),
            clients["AI Manager"].setup_hook(),
            clients["AI Marketing"].setup_hook(),
        )

        # Exercise Camat's real retry helper with a transient voice timeout.
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        camat_channel = SimpleNamespace(
            id=2004,
            name="test-voice",
            guild=SimpleNamespace(voice_client=None),
            connect=AsyncMock(side_effect=[asyncio.TimeoutError(), object()]),
        )
        with patch("bot.camat.asyncio.sleep", new_callable=AsyncMock) as sleep:
            connected = await modules["Pak Camat"].connect_camat_voice(camat_channel)
        assert connected is True
        assert camat_channel.connect.await_count == 2
        assert sleep.await_count == 1

        await clients["AI Manager"].remove_cog("AIWorkerCog")
        await clients["AI Marketing"].remove_cog("MarketingCog")
    finally:
        for label in reversed(labels):
            client = clients.get(label)
            module = modules.get(label)
            if client is not None and module is not None:
                await main.close_bot(label, client, module)

asyncio.run(run())
"""

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = os.environ.copy()
            env.update({
                "PYTHONPATH": str(ROOT),
                "POLISI_TOKEN": "dummy-polisi-token",
                "CAMAT_TOKEN": "dummy-camat-token",
                "MANAGER_DISCORD_BOT_TOKEN": "dummy-manager-token",
                "MARKETING_DISCORD_BOT_TOKEN": "dummy-marketing-token",
                "KOTA_FM_TOKEN": "dummy-kotafm-token",
                "DISCORD_OWNER_ID": "123456789",
                "APPROVAL_CHANNEL_ID": "123456789",
                "AI_WORKER_DB_PATH": str(root / "ai_workers.sqlite3"),
                "CAMAT_EXP_DB_PATH": str(root / "camat_exp.sqlite3"),
                "POLISI_DB_PATH": str(root / "polisi.sqlite3"),
                "POLISI_VOICE_CHANNEL_ID": "1001",
                "POLISI_TEST_CHANNEL_ID": "1002",
                "POLISI_CHANNEL_ID": "1003",
                "POLISI_JAIL_CHANNEL_ID": "1004",
                "POLISI_ANNOUNCE_CHANNEL_ID": "1005",
                "POLISI_KEYWORDS_B64": "e30=",
                "CAMAT_RULES_CHANNEL_ID": "2001",
                "CAMAT_ROLE_CHANNEL_ID": "2002",
                "CAMAT_WELCOME_CHANNEL_ID": "2003",
                "CAMAT_VOICE_CHANNEL_ID": "2004",
                "CAMAT_LEVEL_UP_CHANNEL_ID": "2005",
                "CAMAT_TEST_CHANNEL_ID": "2006",
                "CAMAT_KTP_CHANNEL_ID": "2007",
                "CAMAT_FIND_VOICE_CHANNEL_ID": "invalid-optional-id",
                "CAMAT_TEMP_VOICE_CREATE_CHANNEL_ID": "invalid-optional-id",
                "MARKETING_REPORT_CHANNEL_ID": "invalid-optional-id",
                "MARKETING_PUBLISH_CHANNEL_ID": "invalid-optional-id",
                "MARKETING_AUDIT_COOLDOWN_SECONDS": "invalid",
                "MARKETING_AUDIT_INTERVAL_HOURS": "invalid",
                "AI_APPROVAL_TTL_HOURS": "invalid",
                "AI_ALTERNATIVE_MAX_ATTEMPTS": "invalid",
                "INFERENCE_TIMEOUT_SECONDS": "invalid",
                "INFERENCE_MAX_TOKENS": "invalid",
                "HEALTHCHECKS_PING_POLISI_URL": "",
                "HEALTHCHECKS_PING_CAMAT_URL": "",
                "HEALTHCHECKS_PING_MANAGER_URL": "",
                "HEALTHCHECKS_PING_MARKETING_URL": "",
                "HEALTHCHECKS_PING_KOTAFM_URL": "",
            })
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )

        self.assertEqual(
            result.returncode,
            0,
            msg=f"Startup smoke test failed.\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )


    def test_main_import_does_not_require_optional_backup_or_healthchecks(self):
        script = r"""
import sys
sys.modules["ai_workers.backup_job"] = None
sys.modules["ai_workers.healthchecks"] = None
import main
"""
        with tempfile.TemporaryDirectory() as temp:
            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT)
            result = subprocess.run(
                [sys.executable, "-c", script],
                cwd=ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )

        self.assertEqual(
            result.returncode,
            0,
            msg=f"Optional imports blocked startup.\\nSTDOUT:\\n{result.stdout}\\nSTDERR:\\n{result.stderr}",
        )

if __name__ == "__main__":
    unittest.main()
