import types
import unittest
from unittest import mock

import control_center_api
from ai_workers import cog
from ai_workers.inference import InferenceUnavailable


class ManagerFailureLogTest(unittest.TestCase):
    def test_provider_reasons_are_logged_without_secrets(self):
        error = InferenceUnavailable("gagal", failures=[
            {"provider": "Groq", "reason": "HTTP 429: kuota habis untuk rahasia-12345678"},
        ])
        ctx = types.SimpleNamespace()
        with mock.patch.dict("os.environ", {"GROQ_API_KEY": "rahasia-12345678"}), \
                mock.patch.object(control_center_api, "_record_diagnostic") as record:
            cog.record_manager_failure(ctx, 7, "AI gagal", error)

        message = record.call_args.args[4]
        self.assertIn("laporan #7", message)
        self.assertIn("Groq: HTTP 429", message)
        self.assertNotIn("rahasia-12345678", message)
        self.assertTrue(ctx.failure_recorded)
