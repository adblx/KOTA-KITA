
import shutil
import sqlite3
from pathlib import Path
from dotenv import load_dotenv
import os

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)

db = Path(os.getenv("AI_WORKER_DB_PATH", "data/ai_workers.sqlite3"))
if not db.is_absolute():
    db = ROOT / db
db = db.resolve()

print("DATABASE :", db)
print("EXISTS   :", db.exists())

if not db.exists():
    raise SystemExit("DATABASE TIDAK DITEMUKAN")

# Backup database dan seluruh sidecar sebelum pemeriksaan.
backup_dir = db.parent / "diagnostic_backup"
backup_dir.mkdir(exist_ok=True)

for suffix in ("", "-wal", "-shm"):
    source = Path(str(db) + suffix)
    if source.exists():
        target = backup_dir / source.name
        shutil.copy2(source, target)
        print("BACKUP   :", target)

print("SIZE     :", db.stat().st_size, "bytes")

# Pemeriksaan read-only, tidak mengubah database asli.
uri = db.as_uri() + "?mode=ro"
con = sqlite3.connect(uri, uri=True, timeout=15)

try:
    print("INTEGRITY:", con.execute(
        "PRAGMA integrity_check"
    ).fetchall())

    print("PENDING APPROVALS:", con.execute(
        "SELECT COUNT(*) FROM approvals WHERE status = 'PENDING'"
    ).fetchone())
except Exception as exc:
    print("CHECK ERROR:", repr(exc))
finally:
    con.close()
