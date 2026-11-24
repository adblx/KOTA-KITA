
import sqlite3
from pathlib import Path

db = Path("/home/container/data/ai_workers_recovered.sqlite3")

print("FILE ADA:", db.exists())
print("UKURAN:", db.stat().st_size if db.exists() else 0)

if not db.exists():
    raise SystemExit("FILE TIDAK DITEMUKAN")

con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)

try:
    print("INTEGRITY:", con.execute("PRAGMA integrity_check").fetchall())
    print("FOREIGN KEY:", con.execute("PRAGMA foreign_key_check").fetchall())

    for table in ("tasks", "approvals", "audit_log", "role_creation_jobs"):
        try:
            count = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            print(f"{table}: {count}")
        except Exception as e:
            print(f"{table}: ERROR {e}")
finally:
    con.close()
