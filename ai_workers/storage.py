"""SQLite snapshots and safe backup-file utilities."""
from __future__ import annotations

import base64
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Optional

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

_STREAM_MAGIC = b"KOTAKITA1"
_STREAM_CHUNK_SIZE = 1024 * 1024


def _safe_label(label: str) -> str:
    clean = "".join(c for c in label if c.isalnum() or c in "-_")
    return clean[:50] or "backup"


def _temporary_path(directory: Path, prefix: str, suffix: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if directory.is_symlink():
        raise RuntimeError("Backup temporary directory must not be a symlink.")
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=directory)
    os.close(fd)
    return Path(name)


def snapshot_sqlite(db_path: str, output_dir: str, label: str = "ai-worker") -> str:
    """Create a unique, permission-restricted SQLite snapshot via SQLite backup API."""
    src_path = Path(db_path)
    if src_path.is_symlink():
        raise RuntimeError(f"Database path must not be a symlink: {src_path}")
    if not src_path.is_file():
        raise FileNotFoundError(f"Database not found: {src_path}")

    out_dir = Path(output_dir)
    dest = _temporary_path(out_dir, f"{_safe_label(label)}-", ".sqlite3")
    source = target = None
    try:
        source = sqlite3.connect(
            src_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10
        )
        target = sqlite3.connect(dest)
        source.backup(target)
        result = target.execute("PRAGMA integrity_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError("SQLite integrity check failed")
        target.close()
        target = None
        source.close()
        source = None
        os.chmod(dest, 0o600)
        return str(dest)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    finally:
        if target is not None:
            target.close()
        if source is not None:
            source.close()


def encrypt_file(path: str, key: str) -> str:
    """Atomically write a Fernet-encrypted copy before deleting plaintext."""
    if not key:
        raise RuntimeError(
            "Backup encryption key is required; plaintext backup is blocked."
        )
    from cryptography.fernet import Fernet

    src = Path(path)
    if src.is_symlink():
        raise RuntimeError("Plaintext backup source must not be a symlink.")
    if not src.is_file():
        raise FileNotFoundError(str(src))
    encrypted = Fernet(key.encode("utf-8")).encrypt(src.read_bytes())
    dest = src.with_suffix(src.suffix + ".enc")
    fd, temporary_name = tempfile.mkstemp(
        prefix=dest.name + ".", suffix=".tmp", dir=dest.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(encrypted)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, dest)
        src.unlink()
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return str(dest)


def encrypt_file_streaming(path: str, key: str) -> str:
    """Encrypt a large backup with streaming AES-GCM; no whole-file RAM copy."""
    if not key:
        raise RuntimeError("Backup encryption key is required; plaintext backup is blocked.")
    src = Path(path)
    if src.is_symlink():
        raise RuntimeError("Plaintext backup source must not be a symlink.")
    if not src.is_file():
        raise FileNotFoundError(str(src))
    try:
        raw_key = base64.urlsafe_b64decode(key.encode("ascii"))
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Invalid backup encryption key.") from exc
    if len(raw_key) != 32:
        raise ValueError("Invalid backup encryption key.")

    nonce = os.urandom(12)
    encryptor = Cipher(algorithms.AES(raw_key), modes.GCM(nonce)).encryptor()
    dest = src.with_suffix(src.suffix + ".enc")
    fd, temporary_name = tempfile.mkstemp(
        prefix=dest.name + ".", suffix=".tmp", dir=dest.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as output, src.open("rb") as source:
            output.write(_STREAM_MAGIC + nonce)
            while chunk := source.read(_STREAM_CHUNK_SIZE):
                output.write(encryptor.update(chunk))
            output.write(encryptor.finalize())
            output.write(encryptor.tag)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, dest)
        src.unlink()
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return str(dest)


def decrypt_file_streaming(path: str, key: str, output_path: str) -> str:
    """Authenticate and decrypt a streaming AES-GCM backup to a new file."""
    encrypted = Path(path)
    output = Path(output_path)
    if encrypted.is_symlink() or not encrypted.is_file():
        raise FileNotFoundError(str(encrypted))
    try:
        raw_key = base64.urlsafe_b64decode(key.encode("ascii"))
    except (ValueError, UnicodeError) as exc:
        raise ValueError("Invalid backup encryption key.") from exc
    if len(raw_key) != 32:
        raise ValueError("Invalid backup encryption key.")

    fd, temporary_name = tempfile.mkstemp(
        prefix=output.name + ".", suffix=".tmp", dir=output.parent
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as destination, encrypted.open("rb") as source:
            header = source.read(len(_STREAM_MAGIC) + 12)
            if len(header) != len(_STREAM_MAGIC) + 12 or not header.startswith(_STREAM_MAGIC):
                raise ValueError("Unsupported streaming backup format.")
            source.seek(0, os.SEEK_END)
            file_size = source.tell()
            tag_size = 16
            data_start = len(header)
            if file_size < data_start + tag_size:
                raise ValueError("Encrypted backup is truncated.")
            source.seek(file_size - tag_size)
            tag = source.read(tag_size)
            source.seek(data_start)
            decryptor = Cipher(
                algorithms.AES(raw_key), modes.GCM(header[len(_STREAM_MAGIC):], tag)
            ).decryptor()
            remaining = file_size - data_start - tag_size
            while remaining:
                chunk = source.read(min(_STREAM_CHUNK_SIZE, remaining))
                if not chunk:
                    raise ValueError("Encrypted backup is truncated.")
                remaining -= len(chunk)
                destination.write(decryptor.update(chunk))
            destination.write(decryptor.finalize())
            destination.flush()
            os.fsync(destination.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, output)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return str(output)


def is_sensitive_file(path: Path) -> bool:
    """Conservatively exclude credential, key, and hidden path components."""
    parts = tuple(part.casefold() for part in path.parts)
    name = path.name.casefold()
    suffix = path.suffix.casefold()
    sensitive_names = {
        "token", "tokens", "token.json", "secret", "secrets",
        "credentials", "credentials.json", "id_rsa", "id_ed25519",
        "authorized_keys", "service-account.json", "service_account.json",
        "service_account_key.json", "oauth.json", "oauth-token.json",
        "client_secret.json", "google_credentials.json",
    }
    sensitive_suffixes = {
        ".key", ".pem", ".p12", ".pfx", ".ppk", ".jks",
        ".keystore", ".der", ".crt", ".cer",
    }
    markers = (
        "secret", "credential", "private_key", "private-key",
        "api_key", "apikey", "access-token", "access_token",
        "refresh-token", "refresh_token", "service-account",
        "service_account", "oauth", "bot-token", "bot_token",
        "discord-token", "discord_token", "telegram-token",
        "telegram_token", "token",
    )
    return (
        any(part.startswith(".") for part in parts)
        or any(part in sensitive_names for part in parts)
        or any(marker in part for part in parts for marker in markers)
        or name.startswith("id_rsa")
        or name.startswith("id_ed25519")
        or suffix in sensitive_suffixes
    )

def make_report_archive(
    reports_dir: str, output_dir: str, label: str = "reports"
) -> Optional[str]:
    root = Path(reports_dir)
    if root.is_symlink() or not root.is_dir():
        return None
    files = [
        path for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    ]
    files = [
        path for path in files
        if not is_sensitive_file(path.relative_to(root))
    ]
    if not files:
        return None

    out = Path(output_dir)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    dest = _temporary_path(out, f"{_safe_label(label)}-{stamp}-", ".zip")
    try:
        with zipfile.ZipFile(
            dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3
        ) as bundle:
            for path in files:
                bundle.write(path, path.relative_to(root))
        os.chmod(dest, 0o600)
        return str(dest)
    except Exception:
        dest.unlink(missing_ok=True)
        raise


def prune_old_files(directory: str, keep: int = 3) -> None:
    """Prune only this application's encrypted full-backup archives."""
    root = Path(directory)
    if root.is_symlink() or not root.is_dir():
        return
    backups = sorted(
        (
            path for path in root.iterdir()
            if path.is_file()
            and not path.is_symlink()
            and path.name.startswith("kota-kita-full-")
            and path.name.endswith(".zip.enc")
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for path in backups[max(1, keep):]:
        try:
            path.unlink()
        except OSError:
            pass
