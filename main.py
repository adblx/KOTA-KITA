from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env", override=False)

# Import only after .env is loaded: Polisi/Camat validate required IDs at import time.
from bot.polisi import bot as polisi_bot, TOKEN as polisi_token  # noqa: E402
from bot.camat import bot as camat_bot, TOKEN as camat_token  # noqa: E402
from bot.manager import create_manager_bot  # noqa: E402
from bot.marketing import create_marketing_bot  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


async def run_bot(bot, token: str, label: str) -> None:
    async def trace_command_error(ctx, error):
        logging.error(
            "[COMMAND SOURCE] Bot=%s | Bot ID=%s | "
            "Message=%r | Error=%r",
            label,
            bot.user.id if bot.user else "Belum login",
            ctx.message.content,
            error,
        )

    bot.add_listener(trace_command_error, "on_command_error")

    try:
        logging.info("Menjalankan %s...", label)
        await bot.start(token)
    finally:
        if not bot.is_closed():
            await bot.close()


async def main() -> None:
    manager_bot, manager_token = create_manager_bot()
    marketing_bot, marketing_token = create_marketing_bot()

    # Manager reads Marketing's live guild/channel cache for Owner's destination picker.
    manager_bot.marketing_bot = marketing_bot

    clients = [
        (polisi_bot, polisi_token, "Pak Polisi"),
        (camat_bot, camat_token, "Pak Camat"),
        (manager_bot, manager_token, "AI Manager"),
        (marketing_bot, marketing_token, "AI Marketing"),
    ]
    tokens = [token for _, token, _ in clients]
    if len(set(tokens)) != len(tokens):
        raise RuntimeError("Token keempat bot harus berbeda. Periksa .env tanpa membagikan token.")

    tasks = [
        asyncio.create_task(run_bot(client, token, label), name=f"bot:{label}")
        for client, token, label in clients
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(
            *(client.close() for client, _, _ in clients if not client.is_closed()),
            return_exceptions=True,
        )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Kota Kita dihentikan oleh Owner.")
