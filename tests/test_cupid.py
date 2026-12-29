import asyncio
import base64
import io

from PIL import Image

import control_center_api as api
from ai_workers import cupid, cupid_store as store
from tests.test_camat_settings import CamatSettingsTests

BASE = "/api/v1/settings/bots/pak_cupid"


class CupidTests(CamatSettingsTests):
    test_save_media_and_preview = None
    test_listed_features_and_bot_modules_import = None

    def test_settings_and_preview(self):
        features = self.client.get(BASE, headers=self.headers).get_json()["features"]
        self.assertIn("design_public_opened", [item["id"] for item in features])
        preview = self.client.post(BASE + "/design_private/preview", headers=self.headers, json={}).get_json()
        self.assertEqual(Image.open(io.BytesIO(base64.b64decode(preview["image"]))).size, (1000, 700))
        saved = self.client.put(BASE + "/surat", headers=self.headers,
                                json={"values": {"channel": "123456789012345678"}})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(api.get_feature("pak_cupid", "surat")[0]["channel"], "123456789012345678")

    def test_cooldown_only_for_mass_tags(self):
        letter = dict(guild_id="1", sender_id="2", kind="public", target_id="0", body="x")
        self.assertIsNotNone(store.add_letter(target_type="everyone", **letter))
        self.assertIsNone(store.add_letter(target_type="role", **letter))
        self.assertIsNotNone(store.add_letter(target_type="user", **letter))
        self.assertIsNotNone(store.add_letter(target_type="user", **letter))

    def test_match_and_adult_gate(self):
        self.assertEqual(store.add_like(1, 2), (True, False))
        self.assertEqual(store.add_like(2, 1), (True, True))
        self.assertEqual(store.matches(1), ["2"])
        sent = []

        class Response:
            def is_done(self):
                return False

            async def send_message(self, text, **kwargs):
                sent.append(text)

        interaction = type("I", (), {"guild": object(), "response": Response(),
                                     "user": type("U", (), {"id": 5, "roles": []})()})()
        asyncio.run(cupid.handle(interaction, "browse", 0))
        self.assertIn("18 tahun", sent[0])

    def test_views_and_modals_build(self):
        async def build():
            for item in (cupid.surat_panel(), cupid.jodoh_panel(), cupid.letter_view(1), cupid.profile_view(9)):
                item.to_components()
            for form in (cupid.letter_form("private", None, to=True), cupid.letter_form("public", None)):
                form.to_dict()

        asyncio.run(build())
        import bot.cupid
        self.assertEqual(bot.cupid.BOT_METADATA["id"], "pak_cupid")

    def test_voice_setting_and_join(self):
        saved = self.client.put(BASE + "/voice", headers=self.headers,
                                json={"values": {"channel": "123456789012345678"}})
        self.assertEqual(saved.status_code, 200)
        joined = []

        class Channel(cupid.discord.VoiceChannel):
            id, name = 123456789012345678, "Lobby"
            guild = type("G", (), {"id": 1, "voice_client": None})()

            def __init__(self):
                pass

            async def connect(self, **kwargs):
                joined.append(kwargs["self_deaf"])

        channel = Channel()
        guild = type("G", (), {"voice_channels": [channel]})()
        bot = type("B", (), {"guilds": [guild], "voice_clients": [], "get_channel": lambda self, _: channel})()
        asyncio.run(cupid.ensure_voice(bot))
        self.assertEqual(joined, [True])
        features = self.client.get(BASE, headers=self.headers).get_json()["features"]
        voice = next(item for item in features if item["id"] == "voice")
        self.assertEqual(voice["fields"][1]["options"][0]["name"], "🔊 Lobby")
