import unittest
from unittest.mock import patch

import main


class KotaFMProcessIsolationTests(unittest.TestCase):
    def test_child_environment_contains_only_fm_secrets_and_runtime_values(self):
        source = {
            "PATH": "/usr/bin",
            "HOME": "/home/bot",
            "PYTHONPATH": "/custom",
            "KOTA_FM_TOKEN": "fm-secret",
            "KOTA_FM_VOICE_CHANNEL_ID": "1578255816929312859",
            "POLISI_TOKEN": "polisi-secret",
            "CAMAT_TOKEN": "camat-secret",
            "MANAGER_DISCORD_BOT_TOKEN": "manager-secret",
            "MARKETING_DISCORD_BOT_TOKEN": "marketing-secret",
            "INFERENCE_API_KEY": "ai-secret",
            "AI_BACKUP_ENCRYPTION_KEY": "backup-secret",
            "TELEGRAM_BOT_TOKEN": "telegram-secret",
        }

        child = main.build_kota_fm_environment(source)

        self.assertEqual(child["KOTA_FM_TOKEN"], "fm-secret")
        self.assertEqual(child["KOTA_FM_VOICE_CHANNEL_ID"], "1578255816929312859")
        self.assertEqual(child["PATH"], "/usr/bin")
        self.assertIn(str(main.ROOT), child["PYTHONPATH"])
        self.assertNotIn("POLISI_TOKEN", child)
        self.assertNotIn("CAMAT_TOKEN", child)
        self.assertNotIn("MANAGER_DISCORD_BOT_TOKEN", child)
        self.assertNotIn("MARKETING_DISCORD_BOT_TOKEN", child)
        self.assertNotIn("INFERENCE_API_KEY", child)
        self.assertNotIn("AI_BACKUP_ENCRYPTION_KEY", child)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", child)

    def test_kota_fm_is_disabled_by_default(self):
        with patch.dict("os.environ", {}, clear=True):
            self.assertFalse(main.kota_fm_enabled())

    def test_kota_fm_can_be_enabled_explicitly(self):
        with unittest.mock.patch.dict("os.environ", {"KOTA_FM_ENABLED": "true"}):
            self.assertTrue(main.kota_fm_enabled())


if __name__ == "__main__":
    unittest.main()
