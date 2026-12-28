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

    def test_embed_job_is_sent_to_chosen_channel(self):
        import discord
        from ai_workers import camat_role_jobs as jobs
        url = "/api/v1/settings/bots/pak_camat/embed"
        api.publish_channels([{"id": "55", "name": "umum", "category": ""}])
        send = lambda body: self.client.post(url, headers=self.headers, json=body).status_code
        self.assertEqual(send({"channel_id": "1", "title": "A"}), 400)
        self.assertEqual(send({"channel_id": "55"}), 400)
        self.assertEqual(send({"channel_id": "55", "title": "A", "color": "merah"}), 400)
        out = io.BytesIO()
        Image.new("RGB", (30, 20)).save(out, "PNG")
        self.assertEqual(send({"channel_id": "55", "title": "A", "description": "B", "color": "#ff0000",
                               "media": base64.b64encode(out.getvalue()).decode()}), 200)
        sent = []

        class Channel:
            name = "umum"

            async def send(self, **kwargs):
                sent.append(kwargs)

        class Role:
            def __init__(self, role_id, name):
                self.id, self.name = role_id, name

            def is_default(self):
                return self.name == "@everyone"

        class Guild:
            roles = [Role(1, "@everyone"), Role(2, "👨🏻‍💼 Walikota"), Role(3, "👨🏻‍💼 Wakil Walikota"),
                     Role(4, "Sub")]

            def get_channel(self, channel_id):
                return Channel() if channel_id == 55 else None

        asyncio.run(jobs._embed_job(Guild(), api.claim_embed_job()))
        self.assertEqual(sent[0]["embed"].color, discord.Color(0xFF0000))
        self.assertEqual(sent[0]["embed"].image.url, "attachment://gambar.png")
        info = self.client.get(url, headers=self.headers).get_json()
        self.assertEqual(info["jobs"][0]["status"], "SELESAI")
        self.assertIsNone(api.claim_embed_job())

        self.assertEqual(
            jobs._tag_roles("@👨🏻‍💼 Walikota, @👨🏻‍💼Wakil Walikota, @Subscribe @everyone", Guild.roles),
            "<@&2>, <@&3>, @Subscribe @everyone")
        self.assertEqual(jobs._tag_report("<@&2> - a\n@Humas - b"), "\nTidak dikenali: Humas")

        frames = [Image.new("RGB", (400, 200), c) for c in ("black", "white")]
        gif = io.BytesIO()
        frames[0].save(gif, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
        media = base64.b64encode(gif.getvalue()).decode()
        preview = self.client.post(url + "/preview", headers=self.headers,
                                   json={"media": media, "overlay_text": "KOTA KITA"}).get_json()
        self.assertEqual(preview["mime"], "image/gif")
        self.assertEqual(send({"channel_id": "55", "embed": False, "description": "@everyone halo",
                               "media": media, "overlay_text": "HAI"}), 200)
        asyncio.run(jobs._embed_job(Guild(), api.claim_embed_job()))
        self.assertNotIn("embed", sent[1])
        self.assertEqual(sent[1]["content"], "@everyone halo")
        self.assertFalse(sent[1]["allowed_mentions"].everyone)
        self.assertEqual(sent[1]["file"].filename, "gambar.gif")

    def test_load_and_edit_message_by_link(self):
        import discord
        from ai_workers import camat_role_jobs as jobs
        base = "/api/v1/settings/bots/pak_camat/embed"
        link = "https://discord.com/channels/9/55/777"
        edits = []
        old = discord.Embed(title="Lama", description="Halo <@&2>", color=0x112233)
        old.set_footer(text="kaki")

        class Message:
            components = []
            attachments = []
            embeds = [old]
            content = ""
            author = type("A", (), {"id": 1})()

            async def edit(self, **kwargs):
                edits.append(kwargs)

        class Channel:
            name = "umum"

            async def fetch_message(self, message_id):
                return Message()

        class Guild:
            id = 9
            me = type("M", (), {"id": 1})()
            roles = [type("R", (), {"id": 2, "name": "Satpol", "is_default": lambda self: False})()]

            def get_channel(self, channel_id):
                return Channel()

        post = lambda path, body: self.client.post(base + path, headers=self.headers, json=body)
        self.assertEqual(post("/load", {"message_link": "halo"}).status_code, 400)
        job_id = post("/load", {"message_link": link}).get_json()["id"]
        asyncio.run(jobs._embed_job(Guild(), api.claim_embed_job()))
        status = self.client.get(f"{base}/jobs/{job_id}", headers=self.headers).get_json()
        self.assertEqual(status["message"]["description"], "Halo @Satpol")
        self.assertEqual(status["message"]["color"], "#112233")
        body = {"message_link": link, "title": "Baru", "description": "Hai @Satpol", "keep_image": True}
        self.assertEqual(post("", body).status_code, 200)
        asyncio.run(jobs._embed_job(Guild(), api.claim_embed_job()))
        self.assertEqual(edits[0]["embeds"][0].title, "Baru")
        self.assertEqual(edits[0]["embeds"][0].description, "Hai <@&2>")
        self.assertIsNone(edits[0]["embeds"][0].footer.text)
        self.assertEqual(edits[0]["attachments"], [])
        out = io.BytesIO()
        Image.new("RGB", (300, 100), "red").save(out, "PNG")
        icon = base64.b64encode(out.getvalue()).decode()
        self.assertEqual(post("", {**body, "footer_icon": icon}).status_code, 400)
        self.assertEqual(post("", {**body, "footer": "kaki", "footer_icon": icon}).status_code, 200)
        asyncio.run(jobs._embed_job(Guild(), api.claim_embed_job()))
        self.assertEqual(edits[-1]["embeds"][0].footer.icon_url, "attachment://ikon.png")
        self.assertEqual([f.filename for f in edits[-1]["attachments"]], ["ikon.png"])
        del edits[1:]
        notes = self.client.get("/api/v1/notifications", headers=self.headers).get_json()["notifications"]
        self.assertEqual((notes[0]["code"], notes[0]["level"]), ("PESAN_DIEDIT", "info"))
        Guild.me.id = 2
        post("", body)
        asyncio.run(jobs._embed_job(Guild(), api.claim_embed_job()))
        self.assertEqual(len(edits), 1)

    def test_buttons_thread_voting_and_role_approval(self):
        import discord
        from ai_workers import camat_buttons as kb
        from ai_workers import camat_role_jobs as jobs
        base = "/api/v1/settings/bots/pak_camat/embed"
        api.publish_channels([{"id": "55", "name": "umum", "category": ""}])
        api.publish_roles([{"id": "7", "name": "Gamer", "position": 1}])
        send = lambda **body: self.client.post(base, headers=self.headers, json={
            "channel_id": "55", "title": "A", **body})
        button = {"label": "Minta", "action": "role_add", "roles": ["7"], "channel_id": "55", "style": "green"}
        self.assertEqual(send(buttons=[{**button, "roles": ["999"]}]).status_code, 400)
        self.assertEqual(send(buttons=[{"label": "x", "action": "link", "url": "abc"}]).status_code, 400)
        self.assertEqual(send(buttons=[button] * 26).status_code, 400)
        link = {"label": "Web", "action": "link", "url": "https://kota.example/a"}
        self.assertEqual(send(buttons=[button, link], voting=True, thread_name="Diskusi").status_code, 200)
        sent, reactions, threads = [], [], []

        class Sent:
            async def add_reaction(self, emoji):
                reactions.append(emoji)

            async def create_thread(self, name):
                threads.append(name)

        class Channel:
            name = "umum"

            async def send(self, **kwargs):
                sent.append(kwargs)
                return Sent()

        class Guild:
            roles = []

            def get_channel(self, channel_id):
                return Channel()

        async def run():
            await jobs._embed_job(Guild(), api.claim_embed_job())
            return sent[0]["view"].children

        children = asyncio.run(run())
        self.assertEqual((reactions, threads), (["\u2705", "\u274c"], ["Diskusi"]))
        self.assertEqual([getattr(c, "url", None) for c in children][1], link["url"])
        stored = api.get_button(int(children[0].custom_id.split(":")[-1]))
        self.assertEqual(stored["roles"], ["7"])

        class Role:
            def __init__(self, name, position=1, **permissions):
                self.name, self.position, self.managed = name, position, False
                self.permissions = discord.Permissions(**permissions)

            def is_default(self):
                return False

            def __lt__(self, other):
                return self.position < other.position

        me = type("Me", (), {"top_role": Role("Pak Camat", 10)})()
        server = type("G", (), {"me": me, "owner_id": 1})()
        self.assertTrue(kb.is_self_service(Role("\U0001f3ae Gamer"), server))
        for blocked in (Role("\U0001f46e\U0001f3fb\u200d\u2642\ufe0f Satpol"), Role("\U0001f512narapidana"),
                        Role("\u26a0\ufe0f Terlapor"), Role("Mod", ban_members=True), Role("Atas", 20)):
            self.assertFalse(kb.is_self_service(blocked, server), blocked.name)
        member = lambda uid, *roles: type("M", (), {"id": uid, "roles": list(roles)})()
        self.assertTrue(kb.is_verifier(member(5, Role("Sekretaris")), server))
        self.assertFalse(kb.is_verifier(member(5, Role("Satpol")), server))

        parent = {"label": "Hubungi", "action": "reply", "text": "apa?", "buttons": [
            {"label": "Info", "action": "reply", "text": "halo"}]}
        self.assertEqual(send(buttons=[parent]).status_code, 200)
        deeper = {**parent, "buttons": [parent]}
        self.assertEqual(send(buttons=[deeper]).status_code, 400)
        sent.clear()
        replies = []

        deleted = []

        class Response:
            def is_done(self):
                return False

            async def send_message(self, text, **kwargs):
                replies.append((text, kwargs))

        class Inter:
            guild, user, response = Guild(), None, Response()

            def __init__(self, number):
                self.id = number

            async def original_response(self):
                return type("Msg", (), {"id": self.id})()

            async def delete_original_response(self):
                deleted.append(self.id)

        async def press():
            await jobs._embed_job(Guild(), api.claim_embed_job())
            first_id = int(sent[0]["view"].children[0].custom_id.split(":")[-1])
            kb.REPLY_SECONDS = 0.05
            try:
                await kb.handle_button(Inter(100), first_id)
                await asyncio.sleep(0.15)
                self.assertEqual(deleted, [])  # bertombol: menunggu ditekan
                child = replies[0][1]["view"].children[0]
                press_child = Inter(200)
                press_child.message = type("Msg", (), {"id": 100})()
                await child.callback(press_child)
                await asyncio.sleep(0.15)
                self.assertEqual(sorted(deleted), [100, 200])
            finally:
                kb.REPLY_SECONDS = 10
            return [child.item.label]

        self.assertEqual(asyncio.run(press()), ["Info"])

        many = [Role(f"Game {n}") for n in range(45)]
        for number, role in enumerate(many):
            role.id = number

        async def pages():
            return [[child.label for child in kb.RoleRemover(server, many, page).children] for page in (0, 2)]

        first_page, last_page = asyncio.run(pages())
        self.assertEqual((len(first_page), len(last_page), last_page[0]), (22, 7, "Game 40"))

        first = api.create_role_request(9, 5, 7)
        self.assertIsNone(api.create_role_request(9, 5, 7))
        self.assertTrue(api.decide_role_request(first, "DITOLAK", 1))
        self.assertFalse(api.decide_role_request(first, "DISETUJUI", 1))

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
