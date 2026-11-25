import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from ai_workers.inference import InferenceClient


SUCCESS_BODY = json.dumps({
    "candidates": [{
        "finishReason": "STOP",
        "content": {"parts": [{"text": "{\"ok\": true}"}]},
    }]
})


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def text(self):
        return self._body


class FakeResponseContext:
    def __init__(self, transport, response):
        self.transport = transport
        self.response = response

    async def __aenter__(self):
        self.transport.active_requests += 1
        self.transport.max_active_requests = max(
            self.transport.max_active_requests,
            self.transport.active_requests,
        )
        await asyncio.sleep(0.01)
        return self.response

    async def __aexit__(self, exc_type, exc, tb):
        self.transport.active_requests -= 1
        return False


class FakeSession:
    def __init__(self, transport):
        self.transport = transport

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, headers=None, json=None):
        self.transport.payloads.append(json)
        self.transport.urls.append(url)
        if self.transport.responses:
            status, body, response_headers = self.transport.responses.pop(0)
        else:
            status, body, response_headers = 200, SUCCESS_BODY, {}
        return FakeResponseContext(
            self.transport,
            FakeResponse(status, body, response_headers),
        )


class FakeTransport:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.payloads = []
        self.urls = []
        self.active_requests = 0
        self.max_active_requests = 0

    def client_session(self, **kwargs):
        return FakeSession(self)


class InferenceClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_clients_share_one_serial_request_gate(self):
        transport = FakeTransport()
        clients = [
            InferenceClient(
                base_url="https://example.invalid/v1",
                api_key="test-only",
                model="test-model",
                timeout=2,
            )
            for _ in range(4)
        ]

        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.object(InferenceClient, "REQUEST_MIN_INTERVAL_SECONDS", 0),
        ):
            results = await asyncio.gather(*[
                client.chat("system", "user") for client in clients
            ])

        self.assertEqual(results, ['{"ok": true}'] * 4)
        self.assertEqual(transport.max_active_requests, 1)
        self.assertEqual(len(transport.payloads), 4)
        self.assertTrue(all(
            payload["generationConfig"]["responseMimeType"] == "application/json"
            for payload in transport.payloads
        ))

    async def test_retry_after_header_is_honored(self):
        transport = FakeTransport([
            (503, '{"error":"busy"}', {"Retry-After": "7"}),
            (200, SUCCESS_BODY, {}),
        ])
        client = InferenceClient(
            base_url="https://example.invalid/v1",
            api_key="test-only",
            model="test-model",
            timeout=2,
        )
        sleeper = AsyncMock()

        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.object(InferenceClient, "REQUEST_MIN_INTERVAL_SECONDS", 0),
            patch.object(client, "_sleep_before_retry", new=sleeper),
        ):
            result = await client.chat("system", "user")

        self.assertEqual(result, '{"ok": true}')
        sleeper.assert_awaited_once_with(7.0)
        self.assertEqual(len(transport.payloads), 2)

    async def test_plain_text_mode_omits_json_response_format(self):
        transport = FakeTransport()
        client = InferenceClient(
            base_url="https://example.invalid/v1",
            api_key="test-only",
            model="test-model",
            timeout=2,
        )

        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.object(InferenceClient, "REQUEST_MIN_INTERVAL_SECONDS", 0),
        ):
            result = await client.chat("system", "user", json_mode=False)

        self.assertEqual(result, '{"ok": true}')
        self.assertNotIn(
            "responseMimeType",
            transport.payloads[0]["generationConfig"],
        )


if __name__ == "__main__":
    unittest.main()
