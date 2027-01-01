import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_DIR = tempfile.mkdtemp()
os.environ.setdefault("CONTROL_CENTER_DB_PATH", str(Path(_DIR) / "cc.sqlite3"))

import control_center_api as api
from ai_workers import ai_settings, app_approvals
from ai_workers.config import Settings
from ai_workers.database import Database
from ai_workers.inference import InferenceClient

DESCRIPTION = (
    "PUBLISH_COMMUNITY_CONTENT\n<<<MARKETING_ORIGINAL_START>>>\nDELIVERABLE_TYPE=TEXT_PUBLICATION\nUsulan M\n"
    "<<<MARKETING_ORIGINAL_END>>>\n<<<MANAGER_PROPOSAL_START>>>\nDELIVERABLE_TYPE=TEXT_PUBLICATION\nUsulan G\n"
    "<<<MANAGER_PROPOSAL_END>>>"
)


class AppRoutesTest(unittest.TestCase):
    def setUp(self):
        api._init_db()
        folder = Path(tempfile.mkdtemp())
        env = mock.patch.dict(os.environ, {
            "DISCORD_OWNER_ID": "1", "AI_WORKER_DB_PATH": str(folder / "ai.sqlite3"),
            "AI_SETTINGS_PATH": str(folder / "ai.json"), "MARKETING_PUBLISH_CHANNEL_ID": "5",
        })
        env.start()
        self.addCleanup(env.stop)
        file = mock.patch.object(ai_settings, "ENV_FILE", folder / ".env")
        file.start()
        self.addCleanup(file.stop)
        self.env_file = folder / ".env"
        account = mock.patch.object(api, "_current_account", return_value={"role": "Owner"})
        account.start()
        self.addCleanup(account.stop)
        self.client = api.app.test_client()

    def test_approval_preview_then_approve_publishes_the_same_draft(self):
        db = Database(Settings.from_env().database_path)
        _, approval_id = db.create_approval_task(
            title="Ide", description=DESCRIPTION, worker="AI Manager Proposal",
            requested_by="1", ttl_hours=1)

        listed = self.client.get("/api/v1/approvals").get_json()["approvals"]
        self.assertEqual([o["id"] for o in listed[0]["options"]], ["marketing", "manager"])

        with mock.patch.object(app_approvals, "_generate", return_value="Teks siap tayang"):
            preview = self.client.post(f"/api/v1/approvals/{approval_id}/preview",
                                       json={"option": "marketing"}).get_json()
        self.assertEqual(preview["text"], "Teks siap tayang")

        done = self.client.post(f"/api/v1/approvals/{approval_id}", json={"decision": "marketing"})
        self.assertEqual(done.status_code, 200, done.get_json())
        task = db.claim_approved_task(worker="Marketing")
        self.assertEqual(app_approvals.find_draft(task["title"], task["description"]), "Teks siap tayang")
        again = self.client.post(f"/api/v1/approvals/{approval_id}", json={"decision": "manager"})
        self.assertEqual(again.status_code, 409)

    def test_rejection_is_queued_for_an_alternative(self):
        db = Database(Settings.from_env().database_path)
        _, approval_id = db.create_approval_task(
            title="Ide", description=DESCRIPTION, worker="AI Manager Proposal",
            requested_by="1", ttl_hours=1)
        self.client.post(f"/api/v1/approvals/{approval_id}", json={"decision": "reject", "reason": "Kurang pas"})
        self.assertIn((approval_id, "Kurang pas"), app_approvals.take_rejections())

    def test_ai_keys_are_written_to_env_but_never_returned(self):
        added = self.client.post("/api/v1/ai/providers", json={
            "name": "Contoh", "base_url": "https://api.contoh.com/v1", "model": "m-1",
            "key": "sk-rahasia-1234567890"}).get_json()
        self.assertIn("sk-rahasia-1234567890", self.env_file.read_text())
        self.assertNotIn("sk-rahasia", json.dumps(added))
        custom = [p for p in added["providers"] if p["custom"]][0]
        self.assertEqual(custom["key_hint"], "••••7890")

        self.client.put("/api/v1/ai", json={"primary": {"camat": custom["id"]}})
        builtin = InferenceClient().providers_builtin()
        self.assertEqual(ai_settings.arrange(builtin, "camat")[0]["name"], "Contoh")
        self.assertEqual(ai_settings.arrange(builtin, "marketing")[0]["name"], "Google Gemini")

        removed = self.client.delete(f"/api/v1/ai/providers/{custom['id']}").get_json()
        self.assertEqual(len(removed["providers"]), 3)
        self.assertNotIn("sk-rahasia", self.env_file.read_text())

    def test_bad_key_is_refused(self):
        response = self.client.put("/api/v1/ai/providers/groq", json={"key": "abc\nEVIL=1"})
        self.assertEqual(response.status_code, 400)
