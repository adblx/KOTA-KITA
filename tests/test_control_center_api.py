import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import control_center_api as api


class ControlCenterApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        api.DB_PATH = Path(self.temp.name) / "control_center.sqlite3"
        self.previous_monitor_db = os.environ.get("TELEGRAM_MONITOR_DB_PATH")
        os.environ["TELEGRAM_MONITOR_DB_PATH"] = str(Path(self.temp.name) / "telegram_monitor.sqlite3")
        api.SETUP_PIN = "2709"
        api._init_db()
        with api._BOT_RUNTIME_LOCK:
            for state in api._BOT_RUNTIME.values():
                state.update({"status": "unknown", "detail": "Belum menerima status dari supervisor bot.", "updated_at": None, "discord_user_id": None})
        self.client = api.app.test_client()

    def tearDown(self):
        if self.previous_monitor_db is None:
            os.environ.pop("TELEGRAM_MONITOR_DB_PATH", None)
        else:
            os.environ["TELEGRAM_MONITOR_DB_PATH"] = self.previous_monitor_db
        self.temp.cleanup()

    def test_health_and_bootstrap_owner_once(self):
        health = self.client.get("/api/v1/health").get_json()
        self.assertTrue(health["ok"])
        self.assertTrue(health["setup_required"])

        created = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "password": "securepass123"
        })
        self.assertEqual(created.status_code, 201)
        token = created.get_json()["token"]

        second = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner2", "password": "securepass123"
        })
        self.assertEqual(second.status_code, 409)

        accounts = self.client.get("/api/v1/accounts", headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(accounts.status_code, 200)
        self.assertEqual(accounts.get_json()["accounts"][0]["role"], "Owner")

    def test_owner_can_create_and_manage_accounts(self):
        created = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "password": "securepass123"
        }).get_json()
        token = created["token"]
        headers = {"Authorization": f"Bearer {token}"}

        pengurus = self.client.post("/api/v1/accounts", headers=headers, json={
            "username": "pengurus1", "display_name": "Pengurus Satu",
            "password": "password123", "role": "Pengurus"
        })
        self.assertEqual(pengurus.status_code, 201)
        self.assertEqual(pengurus.get_json()["account"]["display_name"], "Pengurus Satu")
        listed = self.client.get("/api/v1/accounts", headers=headers).get_json()["accounts"]
        self.assertEqual(listed[1]["display_name"], "Pengurus Satu")
        account_id = pengurus.get_json()["account"]["id"]

        forbidden = self.client.get("/api/v1/accounts")
        self.assertEqual(forbidden.status_code, 401)

        disabled = self.client.patch(f"/api/v1/accounts/{account_id}", headers=headers, json={"active": False})
        self.assertEqual(disabled.status_code, 200)

        login = self.client.post("/api/v1/auth/login", json={"username": "pengurus1", "password": "password123"})
        self.assertEqual(login.status_code, 401)

        deleted = self.client.delete(f"/api/v1/accounts/{account_id}", headers=headers)
        self.assertEqual(deleted.status_code, 200)

    def test_login_accepts_username_or_unique_display_name(self):
        self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "display_name": "Nama Owner",
            "password": "securepass123"
        })
        by_username = self.client.post("/api/v1/auth/login", json={
            "username": "owner1", "password": "securepass123"
        })
        by_display_name = self.client.post("/api/v1/auth/login", json={
            "username": "Nama Owner", "password": "securepass123"
        })
        self.assertEqual(by_username.status_code, 200)
        self.assertEqual(by_display_name.status_code, 200)

        self.client.post("/api/v1/accounts", headers={
            "Authorization": "Bearer " + by_username.get_json()["token"]
        }, json={
            "username": "pengurus1", "display_name": "Nama Owner",
            "password": "password123", "role": "Pengurus"
        })
        ambiguous = self.client.post("/api/v1/auth/login", json={
            "username": "Nama Owner", "password": "securepass123"
        })
        self.assertEqual(ambiguous.status_code, 401)

    def test_profile_photo_name_and_password_update(self):
        created = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "password": "securepass123"
        }).get_json()
        token = created["token"]
        headers = {"Authorization": f"Bearer {token}"}

        other_session = self.client.post("/api/v1/auth/login", json={
            "username": "owner1", "password": "securepass123"
        }).get_json()["token"]

        photo = __import__("base64").b64encode(b"\xff\xd8\xff" + b"fake-jpeg-payload").decode()
        updated = self.client.patch("/api/v1/auth/profile", headers=headers, json={
            "display_name": "Nama Tampilan Baru", "profile_photo": photo
        })
        self.assertEqual(updated.status_code, 200)
        account = updated.get_json()["account"]
        self.assertEqual(account["username"], "owner1")
        self.assertEqual(account["display_name"], "Nama Tampilan Baru")
        self.assertEqual(account["profile_photo"], photo)

        me = self.client.get("/api/v1/auth/me", headers=headers).get_json()["account"]
        self.assertEqual(me["username"], "owner1")
        self.assertEqual(me["display_name"], "Nama Tampilan Baru")
        self.assertEqual(me["profile_photo"], photo)

        wrong_password = self.client.patch("/api/v1/auth/profile", headers=headers, json={
            "current_password": "wrongpass", "new_password": "newsecurepass123"
        })
        self.assertEqual(wrong_password.status_code, 401)

        changed = self.client.patch("/api/v1/auth/profile", headers=headers, json={
            "current_password": "securepass123", "new_password": "newsecurepass123"
        })
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.client.get("/api/v1/auth/me", headers=headers).status_code, 200)
        self.assertEqual(self.client.get("/api/v1/auth/me", headers={
            "Authorization": f"Bearer {other_session}"
        }).status_code, 401)

        old_login = self.client.post("/api/v1/auth/login", json={
            "username": "owner1", "password": "securepass123"
        })
        self.assertEqual(old_login.status_code, 401)
        new_login = self.client.post("/api/v1/auth/login", json={
            "username": "owner1", "password": "newsecurepass123"
        })
        self.assertEqual(new_login.status_code, 200)

    def test_profile_update_rejects_invalid_photo_and_password_pair(self):
        created = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "password": "securepass123"
        }).get_json()
        headers = {"Authorization": f"Bearer {created['token']}"}

        invalid_photo = self.client.patch("/api/v1/auth/profile", headers=headers, json={
            "profile_photo": "bm90LWEtanBlZw=="
        })
        self.assertEqual(invalid_photo.status_code, 400)

        incomplete_password = self.client.patch("/api/v1/auth/profile", headers=headers, json={
            "new_password": "newsecurepass123"
        })
        self.assertEqual(incomplete_password.status_code, 400)

    def test_last_active_owner_is_protected(self):
        created = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "password": "securepass123"
        }).get_json()
        token = created["token"]
        account_id = created["account"]["id"]
        headers = {"Authorization": f"Bearer {token}"}

        disabled = self.client.patch(f"/api/v1/accounts/{account_id}", headers=headers, json={"active": False})
        self.assertEqual(disabled.status_code, 409)
        deleted = self.client.delete(f"/api/v1/accounts/{account_id}", headers=headers)
        self.assertEqual(deleted.status_code, 409)

    def test_bot_status_requires_login_and_reports_live_registry(self):
        denied = self.client.get("/api/v1/bots/status")
        self.assertEqual(denied.status_code, 401)
        created = self.client.post("/api/v1/setup/bootstrap", json={"setup_pin": "2709", "username": "owner1", "password": "securepass123"}).get_json()
        headers = {"Authorization": "Bearer " + created["token"]}
        api.set_bot_runtime_status("Pak Camat", "online", "Terhubung dan siap di Discord.", 123456)
        response = self.client.get("/api/v1/bots/status", headers=headers)
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual([bot["name"] for bot in payload["bots"]], ["Pak Camat", "Pak Polisi", "AI Manager", "AI Marketing", "Pak Cupid", "KOTA FM", "KOTA KITA Monitor"])
        self.assertEqual(payload["bot_count"], 7)
        self.assertIsNone(next(bot for bot in payload["bots"] if bot["id"] == "kota_fm")["icon"])
        camat = next(bot for bot in payload["bots"] if bot["key"] == "pak_camat")
        self.assertEqual(camat["status"], "online")
        self.assertEqual(camat["runtime_status"], "online")
        self.assertEqual(camat["heartbeat_status"], "unknown")
        self.assertEqual(camat["discord_user_id"], "123456")

    def test_registry_ignores_python_helpers_without_literal_metadata(self):
        with tempfile.TemporaryDirectory() as root_dir:
            bot_dir = Path(root_dir) / "bot"
            bot_dir.mkdir()
            (bot_dir / "registered.py").write_text('BOT_METADATA = {"id": "registered_bot", "name": "Registered Bot", "icon": None}\n', encoding="utf-8")
            (bot_dir / "helper.py").write_text("def helper(): return True\n", encoding="utf-8")
            (bot_dir / "dynamic.py").write_text("BOT_METADATA = build_metadata()\n", encoding="utf-8")
            (bot_dir / "backup.py.bak").write_text("BOT_METADATA = {}\n", encoding="utf-8")
            with patch.object(api, "ROOT", Path(root_dir)):
                found = api._discover_bot_metadata()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["id"], "registered_bot")
        self.assertIsNone(found[0]["icon"])

    def test_disabling_bot_keeps_it_listed_offline_and_icon_setting_is_persisted(self):
        created = self.client.post("/api/v1/setup/bootstrap", json={"setup_pin": "2709", "username": "owner1", "password": "securepass123"}).get_json()
        headers = {"Authorization": "Bearer " + created["token"]}
        changed = self.client.patch("/api/v1/bots/kota_fm/settings", headers=headers, json={"enabled": False, "icon": None})
        self.assertEqual(changed.status_code, 200)
        response = self.client.get("/api/v1/bots/status", headers=headers)
        self.assertEqual(response.status_code, 200)
        fm = next(bot for bot in response.get_json()["bots"] if bot["id"] == "kota_fm")
        self.assertFalse(fm["enabled"])
        self.assertEqual(fm["status"], "offline")
        self.assertIsNone(fm["icon"])

    def test_setup_session_can_read_bot_status(self):
        session = self.client.post("/api/v1/setup/session", json={"setup_pin": "2709"})
        token = session.get_json()["token"]
        response = self.client.get("/api/v1/bots/status", headers={"Authorization": "Bearer " + token})
        self.assertEqual(response.status_code, 200)

    def test_discord_runtime_remains_authoritative_when_healthchecks_is_missing_or_down(self):
        created = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "password": "securepass123"
        }).get_json()
        headers = {"Authorization": "Bearer " + created["token"]}

        monitor_db = Path(os.environ["TELEGRAM_MONITOR_DB_PATH"])
        with sqlite3.connect(monitor_db) as con:
            con.execute("""
                CREATE TABLE check_state (
                    check_name TEXT PRIMARY KEY, status TEXT NOT NULL,
                    last_ping TEXT, updated_at TEXT NOT NULL
                )
            """)
            for name in ("Pak Polisi", "Pak Camat", "AI Manager", "AI Marketing"):
                con.execute(
                    "INSERT INTO check_state VALUES(?,?,?,datetime('now'))",
                    (name, "up", "2026-12-22T00:00:00+00:00"),
                )

        for name in ("Pak Polisi", "Pak Camat", "AI Manager", "AI Marketing"):
            api.set_bot_runtime_status(name, "online", "Discord ready.")

        response = self.client.get("/api/v1/bots/status", headers=headers)
        self.assertEqual(response.status_code, 200)
        bots = response.get_json()["bots"]
        discord_bots = [bot for bot in bots if bot["id"] in {"pak_polisi", "pak_camat", "ai_manager", "ai_marketing"}]
        self.assertEqual(len(discord_bots), 4)
        self.assertTrue(all(bot["status"] == "online" for bot in discord_bots))
        self.assertTrue(all(bot["heartbeat_status"] == "up" for bot in discord_bots))
        self.assertEqual({bot["id"]: bot["status"] for bot in bots if bot["id"] in {"kota_fm", "telegram_monitor"}}, {"kota_fm": "unknown", "telegram_monitor": "unknown"})

        with sqlite3.connect(monitor_db) as con:
            con.execute("UPDATE check_state SET status='grace' WHERE check_name='Pak Camat'")
            con.execute("UPDATE check_state SET status='down' WHERE check_name='AI Manager'")

        response = self.client.get("/api/v1/bots/status", headers=headers)
        bots = {bot["name"]: bot for bot in response.get_json()["bots"]}
        self.assertEqual(bots["Pak Camat"]["status"], "online")
        self.assertEqual(bots["Pak Camat"]["heartbeat_status"], "grace")
        self.assertEqual(bots["AI Manager"]["status"], "online")
        self.assertEqual(bots["AI Manager"]["heartbeat_status"], "down")
        self.assertEqual(bots["Pak Polisi"]["status"], "online")

        # Discord disconnect remains visible even while the secondary
        # Healthchecks signal is healthy or delayed.
        api.set_bot_runtime_status("Pak Camat", "reconnecting", "Discord disconnected.")
        response = self.client.get("/api/v1/bots/status", headers=headers)
        bots = {bot["name"]: bot for bot in response.get_json()["bots"]}
        self.assertEqual(bots["Pak Camat"]["status"], "reconnecting")


    def test_notifications_expire_clear_and_keep_logs(self):
        token = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "password": "securepass123"
        }).get_json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        for status in ("online", "reconnecting", "online", "online"):
            api.set_bot_runtime_status("Pak Camat", status, "uji")
        api.set_bot_runtime_status("Pak Polisi", "offline", "Gagal login Discord: LoginFailure")
        items = self.client.get("/api/v1/notifications", headers=headers).get_json()["notifications"]
        self.assertEqual([i["code"] for i in items], ["BOT_OFFLINE", "BOT_ONLINE", "BOT_RECONNECTING", "BOT_ONLINE"])
        self.assertEqual(items[0]["category"], "fatal")
        self.assertEqual(items[1]["message"], "Pak Camat berhasil online.")
        self.assertIn("Penyebab", items[2]["message"])
        with api._db() as con:
            con.execute("UPDATE cc_notifications SET created_at=datetime('now','-8 days') WHERE id=?", (items[-1]["id"],))
        self.assertEqual(len(self.client.get("/api/v1/notifications", headers=headers).get_json()["notifications"]), 3)
        self.assertEqual(self.client.delete("/api/v1/notifications").status_code, 401)
        self.assertEqual(self.client.delete("/api/v1/notifications", headers=headers).get_json()["deleted"], 3)
        self.assertEqual(self.client.get("/api/v1/notifications", headers=headers).get_json()["notifications"], [])
        self.assertTrue(self.client.get("/api/v1/diagnostics", headers=headers).get_json()["logs"])

    def test_bot_runtime_lifecycle_records_each_transition_and_suppresses_heartbeats(self):
        created = self.client.post("/api/v1/setup/bootstrap", json={
            "setup_pin": "2709", "username": "owner1", "password": "securepass123"
        }).get_json()
        headers = {"Authorization": "Bearer " + created["token"]}

        api.set_bot_runtime_status("Pak Camat", "offline", "Proses dihentikan.")
        api.set_bot_runtime_status("Pak Camat", "offline", "Heartbeat offline berulang.")
        api.set_bot_runtime_status("Pak Camat", "online", "Discord ready.")
        api.set_bot_runtime_status("Pak Camat", "offline", "Koneksi terputus.")

        response = self.client.get("/api/v1/diagnostics", headers=headers)
        self.assertEqual(response.status_code, 200)
        events = [
            item for item in response.get_json()["logs"]
            if item["source"] == "bot_runtime" and item["operation"] == "runtime_status"
        ]
        self.assertEqual(len(events), 3)
        self.assertIn("Koneksi terputus.", events[0]["message"])
        self.assertNotIn("Discord ready.", events[1]["message"])
        self.assertIn("Proses dihentikan.", events[2]["message"])

        notifications = self.client.get("/api/v1/notifications", headers=headers)
        self.assertEqual(notifications.status_code, 200)
        notification_events = [
            item for item in notifications.get_json()["notifications"]
            if item["source"] == "bot_runtime" and item["operation"] == "runtime_status"
        ]
        self.assertEqual([item["id"] for item in notification_events],
                         [item["id"] for item in events])

if __name__ == "__main__":
    unittest.main()
