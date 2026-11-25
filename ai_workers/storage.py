"""Lightweight SQLite snapshot and report archive utilities."""
from __future__ import annotations
import gzip
import os
import shutil
import sqlite3
import time
import zipfile
from pathlib import Path
from typing import Optional

def _safe_label(label: str) -> str:
    clean = "".join(c for c in label if c.isalnum() or c in "-_")
    return clean[:50] or "backup"

def snapshot_sqlite(db_path: str, output_dir: str, label: str = "ai-worker") -> str:
    """Create a consistent SQLite snapshot using SQLite's backup API."""
    src_path = Path(db_path)
    if not src_path.exists():
        raise FileNotFoundError(f"Database not found: {src_path}")
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    dest = out_dir / f"{_safe_label(label)}-{stamp}.sqlite3"
    source = sqlite3.connect(f"file:{src_path.resolve()}?mode=ro", uri=True, timeout=10)
    target = sqlite3.connect(dest)
    try:
        source.backup(target)
        result = target.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError("SQLite integrity check failed")
    finally:
        target.close()
        source.close()
    return str(dest)

def encrypt_file(path: str, key: str) -> str:
    """Encrypt a backup with Fernet; caller must store the key outside Drive."""
    if not key:
        raise RuntimeError("Backup encryption key is required; plaintext backup is blocked.")
    from cryptography.fernet import Fernet
    fernet = Fernet(key.encode("utf-8"))
    src = Path(path)
    dest = src.with_suffix(src.suffix + ".enc")
    dest.write_bytes(fernet.encrypt(src.read_bytes()))
    src.unlink()
    return str(dest)

def make_report_archive(reports_dir: str, output_dir: str, label: str = "reports") -> Optional[str]:
    root = Path(reports_dir)
    if not root.exists() or not any(p.is_file() for p in root.rglob("*")):
        return None
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    dest = out / f"{_safe_label(label)}-{stamp}.zip"
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as zf:
        for p in root.rglob("*"):
            if not p.is_file():
                continue
            # Never archive obvious secrets.
            if p.name.lower() in {".env", "token", "secrets.json", "credentials.json"}:
                continue
            if p.suffix.lower() in {".key", ".pem"}:
                continue
            zf.write(p, p.relative_to(root))
    return str(dest)

def prune_old_files(directory: str, keep: int = 3) -> None:
    """Keep only newest `keep` files in a backup directory."""
    root = Path(directory)
    if not root.exists():
        return
    files = sorted((p for p in root.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in files[max(0, keep):]:
        try:
            p.unlink()
        except OSError:
            pass
