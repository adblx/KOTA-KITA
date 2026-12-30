"""Healthchecks.io heartbeat for each supervised production bot."""
from __future__ import annotations

import asyncio
import logging
import os

import aiohttp


PING_ENV = {
    "Pak Polisi": "HEALTHCHECKS_PING_POLISI_URL",
    "Pak Camat": "HEALTHCHECKS_PING_CAMAT_URL",
    "AI Manager": "HEALTHCHECKS_PING_MANAGER_URL",
    "AI Marketing": "HEALTHCHECKS_PING_MARKETING_URL",
    "Pak Cupid": "HEALTHCHECKS_PING_CUPID_URL",
}


def ping_url_for(label: str) -> str:
    env_name = PING_ENV.get(label)
    return os.getenv(env_name, "").strip() if env_name else ""


def heartbeat_interval() -> int:
    try:
        value = int(os.getenv("HEALTHCHECKS_INTERVAL_SECONDS", "60"))
    except ValueError:
        value = 60
    return max(15, min(300, value))


async def heartbeat_loop(label: str, client) -> None:
    """Ping only while the corresponding Discord client is ready."""
    url = ping_url_for(label)
    if not url:
        logging.warning(
            "Healthchecks ping URL belum dikonfigurasi untuk %s; monitor tidak menerima heartbeat.",
            label,
        )
        return

    await client.wait_until_ready()
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while not client.is_closed():
            if client.is_ready():
                try:
                    async with session.get(url, allow_redirects=False) as response:
                        if response.status < 200 or response.status >= 300:
                            logging.warning(
                                "Healthchecks ping gagal untuk %s: HTTP %s",
                                label,
                                response.status,
                            )
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                    logging.warning(
                        "Healthchecks ping gagal untuk %s: %s",
                        label,
                        type(exc).__name__,
                    )
            await asyncio.sleep(heartbeat_interval())
