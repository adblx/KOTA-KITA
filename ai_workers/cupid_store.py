"""Penyimpanan surat, profil, dan like Pak Cupid (database Control Center)."""
from __future__ import annotations

import json


def create_tables(con) -> None:
    con.execute("""CREATE TABLE IF NOT EXISTS cupid_letters (
        id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        guild_id TEXT NOT NULL, sender_id TEXT NOT NULL, kind TEXT NOT NULL,
        target_type TEXT NOT NULL, target_id TEXT NOT NULL, body TEXT NOT NULL,
        anonymous INTEGER NOT NULL DEFAULT 0, hidden_target INTEGER NOT NULL DEFAULT 0,
        channel_id TEXT NOT NULL DEFAULT '', message_id TEXT NOT NULL DEFAULT '', opened INTEGER NOT NULL DEFAULT 0)""")
    con.execute("""CREATE TABLE IF NOT EXISTS cupid_profiles (
        user_id TEXT PRIMARY KEY, data TEXT NOT NULL, photo BLOB,
        channel_id TEXT NOT NULL DEFAULT '', message_id TEXT NOT NULL DEFAULT '', thread_id TEXT NOT NULL DEFAULT '')""")
    con.execute("CREATE TABLE IF NOT EXISTS cupid_likes (from_id TEXT, to_id TEXT, PRIMARY KEY (from_id, to_id))")
    con.execute("CREATE TABLE IF NOT EXISTS cupid_panels (name TEXT PRIMARY KEY, data TEXT NOT NULL)")


def _db():
    import control_center_api
    return control_center_api._db(timeout=5)


def add_letter(**values) -> int | None:
    """Simpan surat. None bila tag everyone/role masih dalam masa tunggu 24 jam."""
    with _db() as con:
        con.execute("BEGIN IMMEDIATE")
        if values["target_type"] != "user" and con.execute(
                """SELECT 1 FROM cupid_letters WHERE guild_id=? AND sender_id=? AND target_type<>'user'
                   AND created_at > datetime('now','-24 hours')""",
                (values["guild_id"], values["sender_id"])).fetchone():
            return None
        columns = ",".join(values)
        marks = ",".join("?" * len(values))
        return con.execute(f"INSERT INTO cupid_letters({columns}) VALUES({marks})", tuple(values.values())).lastrowid


def get_letter(letter_id) -> dict | None:
    with _db() as con:
        row = con.execute("SELECT * FROM cupid_letters WHERE id=?", (letter_id,)).fetchone()
    return dict(row) if row else None


def set_letter(letter_id, **values) -> None:
    with _db() as con:
        sets = ",".join(f"{key}=?" for key in values)
        con.execute(f"UPDATE cupid_letters SET {sets} WHERE id=?", (*values.values(), letter_id))


def delete_letter(letter_id) -> None:
    with _db() as con:
        con.execute("DELETE FROM cupid_letters WHERE id=?", (letter_id,))


def get_profile(user_id) -> dict | None:
    with _db() as con:
        row = con.execute("SELECT * FROM cupid_profiles WHERE user_id=?", (str(user_id),)).fetchone()
    if not row:
        return None
    return {**dict(row), "data": json.loads(row["data"])}


def save_profile(user_id, data: dict, photo: bytes | None) -> None:
    with _db() as con:
        con.execute("""INSERT INTO cupid_profiles(user_id,data,photo) VALUES(?,?,?)
                       ON CONFLICT(user_id) DO UPDATE SET data=excluded.data, photo=excluded.photo""",
                    (str(user_id), json.dumps(data, ensure_ascii=False), photo))


def set_profile_message(user_id, channel_id, message_id, thread_id) -> None:
    with _db() as con:
        con.execute("UPDATE cupid_profiles SET channel_id=?,message_id=?,thread_id=? WHERE user_id=?",
                    (str(channel_id), str(message_id), str(thread_id), str(user_id)))


def delete_profile(user_id) -> None:
    with _db() as con:
        con.execute("DELETE FROM cupid_profiles WHERE user_id=?", (str(user_id),))
        con.execute("DELETE FROM cupid_likes WHERE from_id=? OR to_id=?", (str(user_id), str(user_id)))


def add_like(from_id, to_id) -> tuple[bool, bool]:
    """(like baru, keduanya saling suka)."""
    with _db() as con:
        new = con.execute("INSERT OR IGNORE INTO cupid_likes VALUES(?,?)", (str(from_id), str(to_id))).rowcount == 1
        back = con.execute("SELECT 1 FROM cupid_likes WHERE from_id=? AND to_id=?",
                           (str(to_id), str(from_id))).fetchone()
    return new, bool(back)


def matches(user_id) -> list[str]:
    with _db() as con:
        rows = con.execute("""SELECT a.to_id FROM cupid_likes a JOIN cupid_likes b
                              ON b.from_id=a.to_id AND b.to_id=a.from_id WHERE a.from_id=?""", (str(user_id),))
        return [row[0] for row in rows]


def candidates(user_id) -> list[str]:
    with _db() as con:
        rows = con.execute("""SELECT user_id FROM cupid_profiles WHERE user_id<>? AND user_id NOT IN
                              (SELECT to_id FROM cupid_likes WHERE from_id=?)""", (str(user_id), str(user_id)))
        return [row[0] for row in rows]


def get_panel(name) -> dict:
    with _db() as con:
        row = con.execute("SELECT data FROM cupid_panels WHERE name=?", (name,)).fetchone()
    return json.loads(row["data"]) if row else {}


def set_panel(name, data: dict) -> None:
    with _db() as con:
        con.execute("INSERT OR REPLACE INTO cupid_panels VALUES(?,?)", (name, json.dumps(data)))
