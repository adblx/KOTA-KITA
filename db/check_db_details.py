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
try:
    print("=== DATABASE INFO ===", flush=True)
    for pragma in ("page_count", "freelist_count", "journal_mode"):
        try:
            print(pragma, con.execute(f"PRAGMA {pragma}").fetchone(), flush=True)
        except sqlite3.Error as exc:
            print(pragma, "ERROR:", repr(exc), flush=True)

    print("\n=== TABLES ===", flush=True)
    tables = con.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ).fetchall()
    print(tables, flush=True)
    for (table,) in tables:
        safe_table = table.replace('"', '""')
        try:
            count = con.execute(f'SELECT COUNT(*) FROM "{safe_table}"').fetchone()
            print(table, "ROWS:", count, flush=True)
        except sqlite3.Error as exc:
            print(table, "ERROR:", repr(exc), flush=True)
finally:
    con.close()
