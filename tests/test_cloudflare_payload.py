import json
import unittest
from unittest import mock

from ai_workers.inference import InferenceClient


class CloudflarePayloadTest(unittest.IsolatedAsyncioTestCase):
    async def test_thinking_is_off_and_empty_answer_explains_why(self):
        sent = {}

        class Response:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def text(self):
                return json.dumps({"choices": [{"finish_reason": "length", "message": {"content": None}}]})

        def post(endpoint, headers, json):
            sent.update(json)
            return Response()

        session = mock.MagicMock()
        session.__aenter__.return_value.post = post
        provider = {"name": "Cloudflare Workers AI", "kind": "openai", "base_url": "https://contoh.com",
                    "api_key": "kunci-rahasia", "model": "@cf/google/gemma-4-26b-a4b-it"}
        with mock.patch("aiohttp.ClientSession", return_value=session):
            with self.assertRaisesRegex(RuntimeError, "alasan berhenti: length"):
                await InferenceClient()._request(provider, "s", "u", 200, False)

        self.assertEqual(sent["chat_template_kwargs"], {"enable_thinking": False})
