import os
import sqlite3
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)
db = Path(os.getenv("AI_WORKER_DB_PATH", "data/ai_workers.sqlite3"))
if not db.is_absolute():
    db = ROOT / db
db = db.resolve()
if not db.is_file():
    raise SystemExit(f"DATABASE TIDAK DITEMUKAN: {db}")

con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
con.row_factory = sqlite3.Row


def test(label, sql):
    print(f"\n=== {label} ===", flush=True)
    try:
        rows = con.execute(sql).fetchall()
        print("BERHASIL | ROWS:", len(rows), flush=True)
        for row in rows[:3]:
            print(tuple(row), flush=True)
    except sqlite3.Error as exc:
        print("GAGAL:", repr(exc), flush=True)


try:
    test("APPROVALS TABLE", """
        SELECT approval_id, task_id, status
        FROM approvals NOT INDEXED
    """)
    test("TASKS TABLE", """
        SELECT task_id, title, status
        FROM tasks NOT INDEXED
    """)
    test("APPROVALS INDEXES", """
        SELECT name, sql FROM sqlite_master
        WHERE type = 'index' AND tbl_name = 'approvals'
    """)
    test("APPROVALS JOIN TASKS", """
        SELECT a.approval_id, a.status, t.title, t.status
        FROM approvals a JOIN tasks t ON t.task_id = a.task_id
    """)
    test("INTEGRITY CHECK", "PRAGMA integrity_check")
finally:
    con.close()
