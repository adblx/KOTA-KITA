
import sqlite3
from pathlib import Path

db = Path("/home/container/data/ai_workers.sqlite3")
con = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)

try:
    print("=== DATABASE INFO ===", flush=True)
    for pragma in ("page_count", "freelist_count", "journal_mode"):
        try:
            print(pragma, con.execute(
                f"PRAGMA {pragma}"
            ).fetchone(), flush=True)
        except Exception as e:
            print(pragma, "ERROR:", repr(e), flush=True)

    print("\n=== TABLES ===", flush=True)
    try:
        tables = con.execute("""
            SELECT name FROM sqlite_master
            WHERE type = 'table'
            ORDER BY name
        """).fetchall()

        print(tables, flush=True)

        for (table,) in tables:
            try:
                count = con.execute(
                    f'SELECT COUNT(*) FROM "{table}"'
                ).fetchone()
                print(table, "ROWS:", count, flush=True)
            except Exception as e:
                print(table, "ERROR:", repr(e), flush=True)

    except Exception as e:
        print("SCHEMA ERROR:", repr(e), flush=True)

finally:
    con.close()
