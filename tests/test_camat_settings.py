import asyncio
import base64
import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image

import control_center_api as api
from ai_workers import camat_welcome


def gif(frames):
    images = [Image.new("RGB", (100, 80), (i * 4 % 255, 20, 90)) for i in range(frames)]
    out = io.BytesIO()
    images[0].save(out, "GIF", save_all=True, append_images=images[1:], duration=50)
    return out.getvalue()


class CamatSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous, api.DB_PATH = api.DB_PATH, Path(self.temp.name) / "cc.sqlite3"
        api.SETUP_PIN = "2709"
        api._init_db()
        self.client = api.app.test_client()
        token = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "password": "securepass123"}).get_json()["token"]
        self.headers = {"Authorization": f"Bearer {token}"}

    def tearDown(self):
        api.DB_PATH = self.previous
        self.temp.cleanup()

    def test_save_media_and_preview(self):
        base = "/api/v1/settings/bots/pak_camat"
        self.assertEqual(self.client.get(base).status_code, 401)
        media = base64.b64encode(gif(60)).decode()
        saved = self.client.put(base + "/welcome", headers=self.headers,
                                json={"values": {"message": "Halo {nama}"}, "media": media})
        self.assertEqual(saved.status_code, 200)
        values, stored = api.get_feature("pak_camat", "welcome")
        self.assertEqual(values["message"], "Halo {nama}")
        image, extension = camat_welcome.render(stored, None, "Budi")
        self.assertEqual(extension, "gif")
        self.assertLessEqual(Image.open(io.BytesIO(image)).n_frames, 40)
        self.assertEqual(Image.open(io.BytesIO(image)).size, (1024, 500))
        preview = self.client.post(base + "/welcome/preview", headers=self.headers, json={"media": media})
        self.assertEqual(preview.get_json()["mime"], "image/gif")
        bad = self.client.put(base + "/welcome", headers=self.headers,
                              json={"media": base64.b64encode(b"bukan gambar").decode()})
        self.assertEqual(bad.status_code, 400)
        self.client.put(base + "/welcome", headers=self.headers, json={"media": ""})
        self.assertIsNone(api.get_feature("pak_camat", "welcome")[1])

    def test_listed_features_and_bot_modules_import(self):
        features = self.client.get("/api/v1/settings/bots/pak_camat", headers=self.headers).get_json()["features"]
        self.assertTrue({"afk", "ghost_ping", "ktp", "rank", "leaderboard", "goodbye", "suggestion", "role_creation"} <= {f["id"] for f in features})

    def test_every_preview_commands_and_role_jobs(self):
        base = "/api/v1/settings/bots/pak_camat"
        out = io.BytesIO()
        Image.new("RGB", (300, 200), (200, 40, 90)).save(out, "PNG")
        media = base64.b64encode(out.getvalue()).decode()
        for feature in ("welcome", "goodbye", "levelup", "ktp", "rank", "leaderboard", "suggestion"):
            for body in ({"media": media}, {"media": ""}):
                response = self.client.post(f"{base}/{feature}/preview", headers=self.headers, json=body)
                self.assertEqual(response.status_code, 200, (feature, response.get_json()))
        put = lambda f, v: self.client.put(f"{base}/{f}", headers=self.headers, json={"values": v}).status_code
        self.assertEqual(put("ktp", {"cmd_show": "rank"}), 400)
        self.assertEqual(put("ktp", {"cmd_show": "dua kata"}), 400)
        self.assertEqual(put("rank", {"command": "poinku"}), 200)
        camat_welcome._aliases = (0.0, {})
        self.assertEqual(asyncio.run(camat_welcome.resolve_command("poinku")), "rank")
        self.assertIsNone(asyncio.run(camat_welcome.resolve_command("rank")))
        jobs = base + "/role-jobs"
        self.assertEqual(self.client.post(jobs, headers=self.headers,
                         json={"names": ["A"], "permissions": ["administrator"]}).status_code, 400)
        self.assertEqual(self.client.post(jobs, headers=self.headers,
                         json={"names": ["A", "B", "A"], "permissions": ["connect"]}).status_code, 200)
        job = api.claim_role_job()
        self.assertEqual(job["names"], ["A", "B"])
        self.assertIsNone(api.claim_role_job())
        camat_welcome._aliases = (0.0, {})
