import asyncio
import json
import unittest
from unittest.mock import patch

from ai_workers.inference import InferenceClient


class FakeResponse:
    status = 200

    async def text(self):
        return json.dumps({"choices": [{"message": {"content": "hasil tes"}}]})


class FakeResponseContext:
    async def __aenter__(self):
        return FakeResponse()

    async def __aexit__(self, *args):
        return False


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, *args, **kwargs):
        self.payload = kwargs["json"]
        return FakeResponseContext()


class InferenceClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_plain_text_mode_omits_json_response_format(self):
        session = FakeSession()
        client = InferenceClient()
        provider = {
            "name": "Groq",
            "kind": "openai",
            "base_url": "https://api.groq.com/openai/v1",
            "api_key": "test-only",
            "model": "openai/gpt-oss-120b",
        }
        with patch("ai_workers.inference.aiohttp.ClientSession", return_value=session):
            result = await client._request(
                provider, "system", "user", 128, json_mode=False
            )

        self.assertEqual(result, "hasil tes")
        self.assertNotIn("response_format", session.payload)

    async def test_json_mode_sets_json_response_format(self):
        session = FakeSession()
        client = InferenceClient()
        provider = {
            "name": "Groq",
            "kind": "openai",
            "base_url": "https://api.groq.com/openai/v1",
            "api_key": "test-only",
            "model": "openai/gpt-oss-120b",
        }
        with patch("ai_workers.inference.aiohttp.ClientSession", return_value=session):
            result = await client._request(
                provider, "system", "user", 128, json_mode=True
            )

        self.assertEqual(result, "hasil tes")
        self.assertEqual(session.payload["response_format"], {"type": "json_object"})

    async def test_rejects_unapproved_model_before_network_request(self):
        client = InferenceClient()
        provider = {
            "name": "Groq",
            "kind": "openai",
            "base_url": "https://api.groq.com/openai/v1",
            "api_key": "test-only",
            "model": "unapproved-model",
        }
        with self.assertRaisesRegex(RuntimeError, "daftar model gratis"):
            await client._request(provider, "system", "user", 128, True)


if __name__ == "__main__":
    unittest.main()
