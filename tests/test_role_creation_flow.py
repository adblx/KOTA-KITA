from pathlib import Path

from ai_workers.database import Database


def make_job(db: Database, *, requested_by: int = 100):
    return db.create_role_approval(
        title="Buat role: Tester",
        description="Pengajuan uji",
        requested_by=requested_by,
        ttl_hours=72,
        guild_id=200,
        role_name="Tester",
        purpose="Role pengujian",
        permissions={"view_channel": True, "send_messages": True},
    )


def test_role_job_requires_owner_approval_and_claim_is_single_use(tmp_path: Path):
    db = Database(tmp_path / "workers.sqlite3")
    task_id, approval_id = make_job(db)

    assert db.list_pending_role_approvals() == [approval_id]
    assert db.claim_role_creation(approval_id) is None

    ok, _ = db.decide_approval(
        approval_id, owner_id=100, actor_id=999, decision="APPROVED"
    )
    assert not ok
    ok, _ = db.decide_approval(
        approval_id, owner_id=100, actor_id=100, decision="APPROVED"
    )
    assert ok

    claimed = db.claim_role_creation(approval_id)
    assert claimed is not None
    assert claimed["task_id"] == task_id
    assert db.claim_role_creation(approval_id) is None

    assert db.finish_role_creation(approval_id, success=True, role_id=300)
    job = db.get_role_creation_job(approval_id)
    assert job["status"] == "COMPLETED"
    assert job["role_id"] == "300"


def test_rejected_role_job_never_enters_execution_queue(tmp_path: Path):
    db = Database(tmp_path / "workers.sqlite3")
    _, approval_id = make_job(db)
    ok, _ = db.decide_approval(
        approval_id, owner_id=100, actor_id=100,
        decision="REJECTED", reason="Tidak diperlukan",
    )
    assert ok
    assert db.claim_role_creation(approval_id) is None
    assert db.list_pending_role_approvals() == []


def test_interrupted_creation_is_quarantined_not_retried(tmp_path: Path):
    db = Database(tmp_path / "workers.sqlite3")
    _, approval_id = make_job(db)
    ok, _ = db.decide_approval(
        approval_id, owner_id=100, actor_id=100, decision="APPROVED"
    )
    assert ok
    assert db.claim_role_creation(approval_id) is not None

    # Simulate a process restart while the job was CREATING.
    assert db.recover_role_creation_jobs() == []
    job = db.get_role_creation_job(approval_id)
    assert job["status"] == "FAILED"
    assert "pemeriksaan manual" in job["error"].lower()
