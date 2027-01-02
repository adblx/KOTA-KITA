import asyncio
import base64
import io
from unittest.mock import patch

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

    def test_join_voice_from_env(self):
        joined = []

        class Channel(cupid.discord.VoiceChannel):
            id, name = 123456789012345678, "Lobby"
            guild = type("G", (), {"id": 1, "voice_client": None, "me": None})()

            def __init__(self):
                pass

            async def connect(self, **kwargs):
                joined.append(kwargs["self_deaf"])

        wanted = []
        bot = type("B", (), {"get_channel": lambda self, key: wanted.append(key) or Channel()})()
        with patch.dict("os.environ", {"CUPID_VOICE_CHANNEL_ID": "123456789012345678"}):
            asyncio.run(cupid.ensure_voice(bot))
        self.assertEqual((wanted, joined), ([123456789012345678], [True]))

    def test_bot_without_settings_returns_empty_list(self):
        other = "/api/v1/settings/bots/pak_polisi"
        self.assertEqual(self.client.get(other, headers=self.headers).get_json()["features"], [])
        self.assertEqual(self.client.put(other + "/surat", headers=self.headers, json={}).status_code, 404)

    def test_large_camera_photo_is_shrunk(self):
        source = io.BytesIO()
        Image.new("RGB", (6000, 4000), "red").save(source, "JPEG")
        result = Image.open(io.BytesIO(cupid.shrink_photo(source.getvalue())))
        self.assertEqual((result.format, result.size), ("JPEG", (1280, 853)))
        with self.assertRaises(ValueError):
            cupid.shrink_photo(b"bukan foto")

    def test_header_footer_and_thread_title(self):
        source = io.BytesIO()
        Image.new("RGB", (300, 200), "red").save(source, "PNG")
        saved = self.client.put(BASE + "/jodoh_footer", headers=self.headers, json={
            "values": {"enabled": True, "text": "GANG"}, "media": base64.b64encode(source.getvalue()).decode()})
        self.assertEqual(saved.status_code, 200, saved.get_json())
        embed = cupid.discord.Embed()
        files = asyncio.run(cupid.decorate(embed, "jodoh", "Surat #1"))
        self.assertEqual((embed.footer.text, embed.footer.icon_url, embed.author.name, len(files)),
                         ("GANG | Surat #1", "attachment://footer.png", None, 1))
        self.assertEqual(cupid.thread_name("Halo {nama}", "Ei"), "Halo Ei")
