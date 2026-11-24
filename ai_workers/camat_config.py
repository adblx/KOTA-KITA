from __future__ import annotations

import os


def required_id(name: str) -> int:
    value = os.getenv(name, "").strip()
    if not value.isdigit():
        raise RuntimeError(f"{name} wajib diisi dengan Discord ID angka di .env.")
    return int(value)


RULES_CHANNEL_ID = required_id("CAMAT_RULES_CHANNEL_ID")
ROLE_CHANNEL_ID = required_id("CAMAT_ROLE_CHANNEL_ID")
WELCOME_CHANNEL_ID = required_id("CAMAT_WELCOME_CHANNEL_ID")
VOICE_CHANNEL_ID = required_id("CAMAT_VOICE_CHANNEL_ID")
LEVEL_UP_CHANNEL_ID = required_id("CAMAT_LEVEL_UP_CHANNEL_ID")
TEST_CHANNEL_ID = required_id("CAMAT_TEST_CHANNEL_ID")
KTP_CHANNEL_ID = required_id("CAMAT_KTP_CHANNEL_ID")

SUBS_ROLE_NAME = os.getenv("CAMAT_SUBS_ROLE_NAME", "🧩 Subs")
CREATOR_ROLE_NAME = os.getenv("CAMAT_CREATOR_ROLE_NAME", "📷 Konten Kreator")
OWNER_ID = required_id("DISCORD_OWNER_ID")
