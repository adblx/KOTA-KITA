import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import discord
import main


class FakeClient:
    def __init__(self, start_error=None):
        self.closed = False
        self.marketing_bot = None
        self.start_error = start_error

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True

    def add_listener(self, *args, **kwargs):
        pass

    async def start(self, token):
        if self.start_error is not None:
            raise self.start_error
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

    async def test_factory_failure_is_retried(self):
        client = FakeClient()
        with (
            patch(
                "main.create_bot",
                side_effect=[
                    RuntimeError("bad environment"),
                    (client, "test-token", SimpleNamespace()),
                ],
            ) as factory,
            patch("main.asyncio.sleep", new=AsyncMock()) as sleep,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await main.supervise_bot("AI Manager")

        self.assertEqual(factory.call_count, 2)
        sleep.assert_awaited_once_with(5)
        self.assertTrue(client.is_closed())

    async def test_login_failure_is_retried_without_stopping_supervisor(self):
        rejected = FakeClient(start_error=discord.LoginFailure("invalid token"))
        replacement = FakeClient()
        with (
            patch(
                "main.create_bot",
                side_effect=[
                    (rejected, "bad-token", SimpleNamespace()),
                    (replacement, "new-token", SimpleNamespace()),
                ],
            ) as factory,
            patch("main.asyncio.sleep", new=AsyncMock()) as sleep,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await main.supervise_bot("AI Manager")

        self.assertEqual(factory.call_count, 2)
        sleep.assert_awaited_once_with(5)
        self.assertTrue(rejected.is_closed())
        self.assertTrue(replacement.is_closed())

    async def test_duplicate_token_is_rechecked_instead_of_permanently_stopping(self):
        main.ACTIVE_TOKENS["other bot"] = "duplicate-token"
        duplicate = FakeClient()
        replacement = FakeClient()
        with (
            patch(
                "main.create_bot",
                side_effect=[
                    (duplicate, "duplicate-token", SimpleNamespace()),
                    (replacement, "unique-token", SimpleNamespace()),
                ],
            ) as factory,
            patch("main.asyncio.sleep", new=AsyncMock()) as sleep,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await main.supervise_bot("AI Manager")

        self.assertEqual(factory.call_count, 2)
        sleep.assert_awaited_once_with(5)
        self.assertTrue(duplicate.is_closed())
        self.assertTrue(replacement.is_closed())

    async def test_unexpected_supervisor_cancellation_is_retried_locally(self):
        shutdown_event = asyncio.Event()
        calls = 0

        async def cancel_supervisor(label):
            nonlocal calls
            calls += 1
            if calls == 2:
                shutdown_event.set()
            raise asyncio.CancelledError

        with (
            patch("main.supervise_bot", side_effect=cancel_supervisor),
            patch("main.asyncio.sleep", new=AsyncMock()),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await main.guarded_supervisor("AI Manager", shutdown_event)

        self.assertEqual(calls, 2)

    async def test_heartbeat_retries_after_unexpected_failure(self):
        client = FakeClient()
        heartbeat = AsyncMock(side_effect=[RuntimeError("temporary"), asyncio.CancelledError()])
        with (
            patch("ai_workers.healthchecks.heartbeat_loop", new=heartbeat),
            patch("main.asyncio.sleep", new=AsyncMock()) as sleep,
        ):
            with self.assertRaises(asyncio.CancelledError):
                await main.run_heartbeat("AI Manager", client)

        self.assertEqual(heartbeat.await_count, 2)
        sleep.assert_awaited_once_with(30)

    async def test_one_cancelled_supervisor_does_not_cancel_the_other_three(self):
        labels = ("Pak Polisi", "Pak Camat", "AI Manager", "AI Marketing")
        shutdown_event = asyncio.Event()
        started = {label: asyncio.Event() for label in labels}
        polisi_retried = asyncio.Event()
        calls = {label: 0 for label in labels}

        async def fake_supervise(label):
            calls[label] += 1
            started[label].set()
            if label == "Pak Polisi" and calls[label] == 1:
                raise asyncio.CancelledError
            if label == "Pak Polisi":
                polisi_retried.set()
            await shutdown_event.wait()

        with (
            patch("main.supervise_bot", side_effect=fake_supervise),
            patch("main.asyncio.sleep", new=AsyncMock()),
        ):
            tasks = [
                asyncio.create_task(
                    main.guarded_supervisor(label, shutdown_event)
                )
                for label in labels
            ]
            try:
                await asyncio.wait_for(
                    asyncio.gather(*(event.wait() for event in started.values())),
                    timeout=2,
                )
                await asyncio.wait_for(polisi_retried.wait(), timeout=2)
                self.assertTrue(all(not task.done() for task in tasks))
                self.assertEqual(calls["Pak Camat"], 1)
                self.assertEqual(calls["AI Manager"], 1)
                self.assertEqual(calls["AI Marketing"], 1)
            finally:
                shutdown_event.set()
                await asyncio.gather(*tasks, return_exceptions=True)

    def test_retry_delay_is_bounded(self):
        self.assertEqual(main.retry_delay(0), 5)
        self.assertEqual(main.retry_delay(1), 10)
        self.assertEqual(main.retry_delay(100), 300)


if __name__ == "__main__":
    unittest.main()
