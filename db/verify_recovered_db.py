import os
import sqlite3
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)
db = Path(os.getenv("AI_WORKER_DB2_PATH", "data/ai_workers_emergency.sqlite3"))
if not db.is_absolute():
    db = ROOT / db
db = db.resolve()

print("FILE:", db)
print("FILE ADA:", db.is_file())
print("UKURAN:", db.stat().st_size if db.is_file() else 0)
if not db.is_file():
    raise SystemExit("FILE TIDAK DITEMUKAN")

con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)
try:
    print("INTEGRITY:", con.execute("PRAGMA integrity_check").fetchall())
    print("FOREIGN KEY:", con.execute("PRAGMA foreign_key_check").fetchall())
    for table in ("tasks", "approvals", "audit_log", "role_creation_jobs"):
        try:
            count = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            print(f"{table}: {count}")
        except sqlite3.Error as exc:
            print(f"{table}: ERROR {exc}")
finally:
    con.close()
