import tempfile
import unittest
from pathlib import Path

import control_center_api as api


class ControlCenterApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        api.DB_PATH = Path(self.temp.name) / "control_center.sqlite3"
        api.SETUP_PIN = "2709"
        api._init_db()
        self.client = api.app.test_client()

    def tearDown(self):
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


if __name__ == "__main__":
    unittest.main()
