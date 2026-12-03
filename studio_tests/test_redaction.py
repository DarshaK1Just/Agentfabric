"""Secret redaction must not erase numeric LLM usage counters, and must still hide real credentials."""
import unittest

from .helpers import studio_required


@studio_required
class RedactionCounterTests(unittest.TestCase):
    def test_numeric_usage_counters_survive_but_credentials_do_not(self):
        from agentfabric.studio.util import REDACTED, redact
        clean, changed = redact({"gen_ai.usage.input_tokens": 120, "gen_ai.usage.output_tokens": "45", "llm.token_count.prompt": 7,
                                 "max_tokens": 512, "usage.total_tokens": 9,
                                 "token": "abc", "access_token": 123456, "api_key": "k", "authorization": "x", "Cookie": "c",
                                 "auth.tokens": "not-a-number", "refresh_tokens": "a1b2c3d4e5f6a7b8", "password": 12345})
        for key in ("gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "llm.token_count.prompt", "max_tokens", "usage.total_tokens"):
            self.assertNotEqual(clean[key], REDACTED, key)
        for key in ("token", "access_token", "api_key", "authorization", "Cookie", "auth.tokens", "refresh_tokens", "password"):
            self.assertEqual(clean[key], REDACTED, key)
        self.assertTrue(changed)
