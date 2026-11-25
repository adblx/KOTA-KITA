import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

from ai_workers.inference import InferenceClient, InferenceUnavailable


GEMINI_SUCCESS = json.dumps({
    "candidates": [{
        "finishReason": "STOP",
        "content": {"parts": [{"text": '{"ok": true}'}]},
    }]
})
OPENAI_SUCCESS = json.dumps({
    "choices": [{"message": {"content": '{"fallback": true}'}}]
})


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def text(self):
        return self._body


class FakeResponseContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeSession:
    def __init__(self, transport):
        self.transport = transport

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, headers=None, json=None):
        self.transport.urls.append(url)
        self.transport.payloads.append(json)
        status, body, response_headers = self.transport.responses.pop(0)
        return FakeResponseContext(FakeResponse(status, body, response_headers))


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []
        self.payloads = []

    def client_session(self, **kwargs):
        return FakeSession(self)


class InferenceClientTests(unittest.IsolatedAsyncioTestCase):
    def primary(self):
        return InferenceClient(
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="primary-test-key",
            model="gemini-test",
            timeout=2,
        )

    def empty_fallback_env(self):
        values = {}
        for prefix in (
            "GROQ", "MISTRAL", "CLOUDFLARE", "OPENROUTER",
            "COHERE", "SAMBANOVA", "NVIDIA",
        ):
            values[f"{prefix}_BASE_URL"] = ""
            values[f"{prefix}_API_KEY"] = ""
            values[f"{prefix}_MODEL"] = ""
        values["CLOUDFLARE_ACCOUNT_ID"] = ""
        return values

    async def test_primary_success_does_not_attempt_fallback(self):
        transport = FakeTransport([(200, GEMINI_SUCCESS, {})])
        client = self.primary()
        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.dict(os.environ, self.empty_fallback_env(), clear=False),
        ):
            result = await client.chat("system", "user")

        self.assertEqual(result, '{"ok": true}')
        self.assertEqual(client.last_provider, "Google Gemini")
        self.assertEqual(len(transport.urls), 1)

    async def test_fallback_waits_ten_seconds_and_reports_provider(self):
        transport = FakeTransport([
            (503, '{"error":{"message":"quota"}}', {}),
            (200, OPENAI_SUCCESS, {}),
        ])
        client = self.primary()
        env = self.empty_fallback_env()
        env.update({
            "GROQ_BASE_URL": "https://api.groq.com/openai/v1",
            "GROQ_API_KEY": "groq-test-key",
            "GROQ_MODEL": "test-free-model",
        })
        sleeper = AsyncMock()
        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.dict(os.environ, env, clear=False),
            patch("ai_workers.inference.asyncio.sleep", new=sleeper),
        ):
            result = await client.chat("system", "user")

        self.assertEqual(result, '{"fallback": true}')
        self.assertEqual(client.last_provider, "Groq")
        self.assertEqual(len(client.last_failures), 1)
        self.assertEqual(client.last_failures[0]["provider"], "Google Gemini")
        sleeper.assert_awaited_once_with(10)
        self.assertEqual(len(transport.urls), 2)
        self.assertTrue(transport.urls[1].endswith("/chat/completions"))

    async def test_failed_provider_is_not_retried(self):
        transport = FakeTransport([(503, '{"error":"busy"}', {})])
        client = self.primary()
        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.dict(os.environ, self.empty_fallback_env(), clear=False),
        ):
            with self.assertRaises(InferenceUnavailable) as caught:
                await client.chat("system", "user")

        self.assertEqual(len(transport.urls), 1)
        self.assertEqual(len(caught.exception.failures), 8)
        self.assertEqual(caught.exception.failures[0]["provider"], "Google Gemini")
        self.assertEqual(caught.exception.failures[-1]["provider"], "NVIDIA NIM")


if __name__ == "__main__":
    unittest.main()
