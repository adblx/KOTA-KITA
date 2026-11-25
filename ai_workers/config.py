
"""Unified configuration for approvals, alternatives, backups, Drive and inference."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Pastikan .env dimuat sebelum variabel konfigurasi dibaca.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"
load_dotenv(ENV_FILE, override=False)


def env_bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {
        "1", "true", "yes", "on"
    }


@dataclass(frozen=True)
class Settings:
    owner_id: int
    database_path: Path
    approval_channel_id: int | None
    ollama_base_url: str
    ollama_model: str
    approval_ttl_hours: int
    alternative_max_attempts: int
    ollama_enabled: bool

    @classmethod
    def from_env(cls) -> "Settings":
        owner = os.getenv("DISCORD_OWNER_ID", "").strip()
        if not owner.isdigit():
            raise RuntimeError(
                "DISCORD_OWNER_ID wajib diisi dengan Discord User ID Owner."
            )

        channel = os.getenv("APPROVAL_CHANNEL_ID", "").strip()

        db_path = Path(
            os.getenv("AI_WORKER_DB_PATH", "data/ai_workers.sqlite3")
        )
        if not db_path.is_absolute():
            db_path = PROJECT_ROOT / db_path

        return cls(
            owner_id=int(owner),
            database_path=db_path,
            approval_channel_id=int(channel) if channel.isdigit() else None,
            ollama_base_url=os.getenv(
                "OLLAMA_BASE_URL",
                "http://127.0.0.1:11434"
            ).rstrip("/"),
            ollama_model=os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
            approval_ttl_hours=max(
                1, int(os.getenv("AI_APPROVAL_TTL_HOURS", "72"))
            ),
            alternative_max_attempts=max(
                0,
                min(5, int(os.getenv("AI_ALTERNATIVE_MAX_ATTEMPTS", "3")))
            ),
            ollama_enabled=env_bool("OLLAMA_ENABLED", False),
        )


# Storage / Drive
DB_PATH = os.getenv(
    "AI_WORKER_DB_PATH", "data/ai_workers.sqlite3"
)
CAMAT_EXP_DB_PATH = os.getenv(
    "CAMAT_EXP_DB_PATH", "data/camat_exp.sqlite3"
)
POLISI_DB_PATH = os.getenv(
    "POLISI_DB_PATH", "data/polisi.sqlite3"
)
TELEGRAM_MONITOR_DB_PATH = os.getenv(
    "TELEGRAM_MONITOR_DB_PATH", "data/telegram_monitor.sqlite3"
)
REPORTS_DIR = os.getenv(
    "AI_WORKER_REPORTS_DIR", "data/reports"
)
BACKUP_DIR = os.getenv(
    "AI_WORKER_BACKUP_DIR", "data/backups"
)
BACKUP_ENCRYPTION_KEY = os.getenv(
    "AI_BACKUP_ENCRYPTION_KEY", ""
).strip()

DRIVE_ENABLED = env_bool("GOOGLE_DRIVE_ENABLED", False)
DRIVE_FOLDER_ID = os.getenv("GOOGLE_DRIVE_FOLDER_ID", "").strip()
GOOGLE_OAUTH_CLIENT_ID = os.getenv(
    "GOOGLE_OAUTH_CLIENT_ID", ""
).strip()
GOOGLE_OAUTH_CLIENT_SECRET = os.getenv(
    "GOOGLE_OAUTH_CLIENT_SECRET", ""
).strip()
GOOGLE_OAUTH_REFRESH_TOKEN = os.getenv(
    "GOOGLE_OAUTH_REFRESH_TOKEN", ""
).strip()


# AI inference provider
INFERENCE_BASE_URL = os.getenv(
    "INFERENCE_BASE_URL", ""
).strip().rstrip("/")
INFERENCE_API_KEY = os.getenv(
    "INFERENCE_API_KEY", ""
).strip()
INFERENCE_MODEL = os.getenv(
    "INFERENCE_MODEL", ""
).strip()
INFERENCE_TIMEOUT_SECONDS = float(
    os.getenv("INFERENCE_TIMEOUT_SECONDS", "45")
)
INFERENCE_MAX_TOKENS = max(
    64,
    min(4096, int(os.getenv("INFERENCE_MAX_TOKENS", "1200")))
)


# Safe startup diagnostics: never print the API key.
print("Inference config check:")
print("ENV FILE:", ENV_FILE)
print("ENV FILE EXISTS:", ENV_FILE.is_file())
print("BASE_URL set:", bool(INFERENCE_BASE_URL))
print("MODEL:", INFERENCE_MODEL or "(kosong)")
print("API_KEY set:", bool(INFERENCE_API_KEY))
print("TIMEOUT:", INFERENCE_TIMEOUT_SECONDS)
