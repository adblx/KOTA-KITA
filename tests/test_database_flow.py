from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import os
from concurrent.futures import ThreadPoolExecutor

from ai_workers.database import Database


class DatabaseFlowTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.db = Database(Path(self.temp.name) / "lab.sqlite3")

    def tearDown(self):
        self.temp.cleanup()

    def test_database_file_permissions_are_private(self):
        if os.name == "posix":
            self.assertEqual(self.db.path.stat().st_mode & 0o777, 0o600)

    def test_owner_selection_hands_off_only_selected_marketing_section(self):
        description = (
            "PUBLISH_COMMUNITY_CONTENT\n"
            "<<<MARKETING_ORIGINAL_START>>>\n"
            "DELIVERABLE_TYPE=NATIVE_POLL\nUsulan asli\n"
            "<<<MARKETING_ORIGINAL_END>>>\n"
            "<<<MANAGER_PROPOSAL_START>>>\n"
            "DELIVERABLE_TYPE=TEXT_PUBLICATION\nAlternatif Manager\n"
            "<<<MANAGER_PROPOSAL_END>>>"
        )
        _, approval_id = self.db.create_approval_task(
            title="Uji pilihan Owner", description=description,
            worker="AI Manager Proposal", requested_by="100", ttl_hours=24,
        )
        ok, _ = self.db.decide_approval(
            approval_id, owner_id=100, actor_id=100, decision="APPROVED",
            reason="OWNER_SELECTED_MARKETING",
        )
        self.assertTrue(ok)
        with self.db.connect() as con:
            child = con.execute(
                "SELECT * FROM tasks WHERE worker='Marketing'"
            ).fetchone()
        self.assertIsNotNone(child)
        self.assertIn("DELIVERABLE_TYPE=NATIVE_POLL", child["description"])
        self.assertNotIn("Alternatif Manager", child["description"])
        self.assertEqual(child["status"], "APPROVED")
        self.assertEqual(child["needs_approval"], 1)

    def test_non_owner_cannot_approve(self):
        _, approval_id = self.db.create_approval_task(
            title="Uji", description="PUBLISH_COMMUNITY_CONTENT",
            worker="AI Manager Proposal", requested_by="100", ttl_hours=24,
        )
        ok, _ = self.db.decide_approval(
            approval_id, owner_id=100, actor_id=200, decision="APPROVED"
        )
        self.assertFalse(ok)
        self.assertEqual(self.db.get_approval(approval_id)["status"], "PENDING")

    def test_task_state_mismatch_does_not_partially_approve(self):
        task_id, approval_id = self.db.create_approval_task(
            title="Uji atomicity", description="PUBLISH_COMMUNITY_CONTENT",
            worker="AI Manager Proposal", requested_by="100", ttl_hours=24,
        )
        with self.db.connect() as con:
            con.execute("UPDATE tasks SET status='FAILED' WHERE task_id=?", (task_id,))
        ok, _ = self.db.decide_approval(
            approval_id, owner_id=100, actor_id=100, decision="APPROVED"
        )
        self.assertFalse(ok)
        approval = self.db.get_approval(approval_id)
        self.assertEqual(approval["status"], "PENDING")
        self.assertEqual(approval["task_status"], "FAILED")

    def test_direct_owner_task_is_marked_as_no_additional_approval(self):
        task_id = self.db.create_direct_task(
            title="Direct Owner", description="PUBLISH_COMMUNITY_CONTENT\nDIRECT_OWNER_INSTRUCTION",
            worker="Marketing", requested_by="100",
        )
        task = self.db.get_task(task_id)
        self.assertEqual(task["status"], "APPROVED")
        self.assertEqual(task["needs_approval"], 0)

    def test_concurrent_workers_claim_task_only_once(self):
        self.db.create_direct_task(
            title="Direct Owner", description="PUBLISH_COMMUNITY_CONTENT",
            worker="Marketing", requested_by="100",
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            claims = list(pool.map(lambda _: self.db.claim_approved_task("Marketing"), range(8)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_publication_reservation_blocks_duplicate(self):
        task_id = self.db.create_direct_task(
            title="Direct Owner", description="PUBLISH_COMMUNITY_CONTENT",
            worker="Marketing", requested_by="100",
        )
        first, _ = self.db.reserve_marketing_publication("same-action", task_id)
        second, _ = self.db.reserve_marketing_publication("same-action", task_id)
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertTrue(self.db.finish_marketing_publication(task_id, success=True, channel_id=1, message_id=2, message_url="https://discord.com/channels/1/2/3"))
        third, _ = self.db.reserve_marketing_publication("same-action", task_id)
        self.assertFalse(third)

    def test_manager_report_bootstrap_and_claim(self):
        with self.db.connect() as con:
            con.execute("CREATE TABLE marketing_reports (report_id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, created_at TEXT NOT NULL, report_json TEXT NOT NULL)")
            con.executemany(
                "INSERT INTO marketing_reports(report_id,guild_id,created_at,report_json) VALUES(?,?,?,?)",
                [(1,"guild","2026-01-01T00:00:00+00:00","{}"),(2,"guild","2026-01-02T00:00:00+00:00","{}"),(3,"guild","2026-01-03T00:00:00+00:00","{}")],
            )
        self.db.bootstrap_manager_report_history("guild")
        with self.db.connect() as con:
            rows = con.execute("SELECT report_id,status FROM manager_report_processing ORDER BY report_id").fetchall()
        self.assertEqual([(row["report_id"],row["status"]) for row in rows],[(1,"COMPLETED"),(2,"COMPLETED")])
        self.assertTrue(self.db.claim_manager_report("guild",3))
        self.assertFalse(self.db.claim_manager_report("guild",3))
        self.db.finish_manager_report("guild",3,success=True)
        self.assertFalse(self.db.claim_manager_report("guild",3))


if __name__ == "__main__":
    unittest.main()
