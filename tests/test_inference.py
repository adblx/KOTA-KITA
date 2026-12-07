import asyncio
import json
import unittest
from unittest.mock import patch

from ai_workers.inference import InferenceClient, FREE_MODELS


SUCCESS_BODY = json.dumps({
    "candidates": [{
        "content": {"parts": [{"text": '{"ok": true}'}]}
    }]
})


class FakeResponse:
    status = 200
    def __init__(self, body):
        self._body = body
    async def text(self):
        return self._body


class FakeResponseContext:
    def __init__(self, transport, response):
        self.transport = transport
        self.response = response
    async def __aenter__(self):
        self.transport.active_requests += 1
        self.transport.max_active_requests = max(
            self.transport.max_active_requests, self.transport.active_requests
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
        return FakeResponseContext(self.transport, FakeResponse(SUCCESS_BODY))


class FakeTransport:
    def __init__(self):
        self.payloads = []
        self.urls = []
        self.active_requests = 0
        self.max_active_requests = 0
    def client_session(self, **kwargs):
        return FakeSession(self)


class InferenceClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_multiple_clients_can_make_requests(self):
        transport = FakeTransport()
        model = next(iter(FREE_MODELS["Google Gemini"]))
        clients = [
            InferenceClient(
                base_url="https://example.invalid/v1",
                api_key="test-only", model=model, timeout=2,
            )
            for _ in range(4)
        ]
        with patch(
            "ai_workers.inference.aiohttp.ClientSession",
            side_effect=transport.client_session,
        ):
            results = await asyncio.gather(*[
                client.chat("system", "user") for client in clients
            ])
        self.assertEqual(results, ['{"ok": true}'] * 4)
        self.assertEqual(transport.max_active_requests, 4)
        self.assertEqual(len(transport.payloads), 4)
        self.assertTrue(all(
            payload["generationConfig"]["responseMimeType"] == "application/json"
            for payload in transport.payloads
        ))

    async def test_plain_text_mode_omits_json_response_format(self):
        transport = FakeTransport()
        model = next(iter(FREE_MODELS["Google Gemini"]))
        client = InferenceClient(
            base_url="https://example.invalid/v1",
            api_key="test-only", model=model, timeout=2,
        )
        with patch(
            "ai_workers.inference.aiohttp.ClientSession",
            side_effect=transport.client_session,
        ):
            result = await client.chat("system", "user", json_mode=False)
        self.assertEqual(result, '{"ok": true}')
        self.assertNotIn("responseMimeType", transport.payloads[0]["generationConfig"])


if __name__ == "__main__":
    unittest.main()
