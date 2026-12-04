from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ExampleEnvironmentSecurityTests(unittest.TestCase):
    def test_example_contains_no_live_credentials(self):
        env_file = ROOT / "env.example"
        self.assertTrue(env_file.is_file())
        values = {}
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()

        secret_keys = (
            "POLISI_TOKEN",
            "CAMAT_TOKEN",
            "MANAGER_DISCORD_BOT_TOKEN",
            "MARKETING_DISCORD_BOT_TOKEN",
            "KOTA_FM_TOKEN",
            "INFERENCE_API_KEY",
            "AI_BACKUP_ENCRYPTION_KEY",
            "GOOGLE_OAUTH_CLIENT_SECRET",
            "GOOGLE_OAUTH_REFRESH_TOKEN",
            "TELEGRAM_BOT_TOKEN",
            "HEALTHCHECKS_API_KEY",
        )
        for key in secret_keys:
            with self.subTest(key=key):
                self.assertEqual(values.get(key, ""), "")

    def test_healthcheck_and_telegram_values_are_placeholders(self):
        env_file = ROOT / "env.example"
        values = {}
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()

        expected = (
            "HEALTHCHECKS_PING_POLISI_URL",
            "HEALTHCHECKS_PING_CAMAT_URL",
            "HEALTHCHECKS_PING_MANAGER_URL",
            "HEALTHCHECKS_PING_MARKETING_URL",
            "HEALTHCHECKS_PING_KOTAFM_URL",
            "TELEGRAM_OWNER_ID",
            "TELEGRAM_MONITOR_CHAT_ID",
        )
        for key in expected:
            with self.subTest(key=key):
                self.assertEqual(values.get(key, ""), "")


if __name__ == "__main__":
    unittest.main()
