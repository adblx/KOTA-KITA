import json
import os
import unittest
from unittest.mock import AsyncMock, call, patch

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
    def __init__(self, status, body):
        self.status = status
        self._body = body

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
        status, body = self.transport.responses.pop(0)
        return FakeResponseContext(FakeResponse(status, body))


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
            model="gemini-3.8-flash",
            timeout=2,
        )

    def fallback_env(self):
        return {
            "GROQ_BASE_URL": "https://api.groq.com/openai/v1",
            "GROQ_API_KEY": "groq-test-key",
            "GROQ_MODEL": "openai/gpt-oss-120b",
            "CLOUDFLARE_ACCOUNT_ID": "test-account",
            "CLOUDFLARE_BASE_URL": "",
            "CLOUDFLARE_API_KEY": "cloudflare-test-key",
            "CLOUDFLARE_MODEL": "@cf/google/gemma-4-26b-a4b-it",
        }

    async def test_legacy_gemini_openai_suffix_is_normalized(self):
        client = InferenceClient(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            api_key="primary-test-key",
            model="gemini-3.8-flash",
            timeout=2,
        )
        self.assertEqual(
            client.primary["base_url"],
            "https://generativelanguage.googleapis.com/v1beta",
        )

    async def test_primary_success_does_not_attempt_fallback(self):
        transport = FakeTransport([(200, GEMINI_SUCCESS)])
        client = self.primary()
        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.dict(os.environ, self.fallback_env(), clear=False),
        ):
            result = await client.chat("system", "user")

        self.assertEqual(result, '{"ok": true}')
        self.assertEqual(client.last_provider, "Google Gemini")
        self.assertEqual(len(transport.urls), 1)

    async def test_fallbacks_are_sequential_with_ten_second_delay(self):
        transport = FakeTransport([
            (503, '{"error":{"message":"quota"}}'),
            (503, '{"error":{"message":"busy"}}'),
            (200, OPENAI_SUCCESS),
        ])
        client = self.primary()
        sleeper = AsyncMock()
        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.dict(os.environ, self.fallback_env(), clear=False),
            patch("ai_workers.inference.asyncio.sleep", new=sleeper),
        ):
            result = await client.chat("system", "user")

        self.assertEqual(result, '{"fallback": true}')
        self.assertEqual(client.last_provider, "Cloudflare Workers AI")
        self.assertEqual([f["provider"] for f in client.last_failures], [
            "Google Gemini", "Groq",
        ])
        self.assertEqual(sleeper.await_args_list, [call(10), call(10)])
        self.assertEqual(len(transport.urls), 3)
        self.assertTrue(transport.urls[1].endswith("/chat/completions"))
        self.assertTrue(transport.urls[2].endswith("/chat/completions"))
        self.assertEqual(transport.payloads[1]["model"], "openai/gpt-oss-120b")
        self.assertEqual(
            transport.payloads[2]["model"],
            "@cf/google/gemma-4-26b-a4b-it",
        )

    async def test_paid_or_unapproved_model_is_blocked_before_request(self):
        transport = FakeTransport([
            (503, '{"error":"quota"}'),
            (200, OPENAI_SUCCESS),
        ])
        client = self.primary()
        env = self.fallback_env()
        env["GROQ_MODEL"] = "some-paid-model"
        sleeper = AsyncMock()
        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.dict(os.environ, env, clear=False),
            patch("ai_workers.inference.asyncio.sleep", new=sleeper),
        ):
            result = await client.chat("system", "user")

        self.assertEqual(result, '{"fallback": true}')
        self.assertEqual(client.last_provider, "Cloudflare Workers AI")
        self.assertIn("tidak ada dalam daftar model gratis", client.last_failures[1]["reason"])
        self.assertEqual(len(transport.urls), 2)

    async def test_all_three_fail_without_retries(self):
        transport = FakeTransport([
            (503, '{"error":"busy"}'),
            (503, '{"error":"busy"}'),
            (503, '{"error":"busy"}'),
        ])
        client = self.primary()
        sleeper = AsyncMock()
        with (
            patch("ai_workers.inference.aiohttp.ClientSession", side_effect=transport.client_session),
            patch.dict(os.environ, self.fallback_env(), clear=False),
            patch("ai_workers.inference.asyncio.sleep", new=sleeper),
        ):
            with self.assertRaises(InferenceUnavailable) as caught:
                await client.chat("system", "user")

        self.assertEqual(len(transport.urls), 3)
        self.assertEqual(len(caught.exception.failures), 3)
        self.assertEqual(
            [item["provider"] for item in caught.exception.failures],
            ["Google Gemini", "Groq", "Cloudflare Workers AI"],
        )
        self.assertEqual(sleeper.await_count, 2)


if __name__ == "__main__":
    unittest.main()
