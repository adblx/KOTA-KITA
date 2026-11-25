import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import main


class FakeClient:
    def __init__(self):
        self.closed = False
        self.marketing_bot = None

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True

    def add_listener(self, *args, **kwargs):
        pass

    async def start(self, token):
        raise asyncio.CancelledError


class SupervisorLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        main.ACTIVE_CLIENTS.clear()
        main.ACTIVE_TOKENS.clear()

    async def test_close_bot_closes_client_when_shutdown_fails(self):
        client = FakeClient()

        async def shutdown():
            raise RuntimeError("shutdown failure")

        await main.close_bot(
            "Pak Camat",
            client,
            SimpleNamespace(shutdown=shutdown),
        )

        self.assertTrue(client.is_closed())

    async def test_cancelled_supervisor_closes_client_and_clears_registry(self):
        client = FakeClient()

        with patch(
            "main.create_bot",
            return_value=(client, "test-token", SimpleNamespace()),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await main.supervise_bot("AI Manager")

        self.assertTrue(client.is_closed())
        self.assertNotIn("AI Manager", main.ACTIVE_CLIENTS)
        self.assertNotIn("AI Manager", main.ACTIVE_TOKENS)

    async def test_cancelled_shutdown_still_closes_client(self):
        client = FakeClient()

        async def shutdown():
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await main.close_bot(
                "Pak Polisi",
                client,
                SimpleNamespace(shutdown=shutdown),
            )

        self.assertTrue(client.is_closed())


if __name__ == "__main__":
    unittest.main()
