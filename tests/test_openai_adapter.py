import json
import unittest

from xg_platform.openai_adapter import (
    OFFICIAL_BASE_URL,
    OpenAIAdapterConfig,
    OpenAIResponsesAdapter,
    validate_official_base_url,
)


class OpenAIAdapterTests(unittest.TestCase):
    def test_official_base_url_is_accepted_and_normalized(self):
        self.assertEqual(validate_official_base_url(OFFICIAL_BASE_URL), OFFICIAL_BASE_URL)
        self.assertEqual(validate_official_base_url(OFFICIAL_BASE_URL + "/"), OFFICIAL_BASE_URL)

    def test_http_and_non_official_hosts_are_rejected(self):
        for url in (
            "http://api.openai.com/v1",
            "https://api.openai.com.attacker.invalid/v1",
            "https://attacker.invalid/v1",
            "https://api.openai.com.evil/v1",
            "https://user:pass@api.openai.com/v1",
            "https://api.openai.com:8443/v1",
            "https://api.openai.com/v1?redirect=1",
            "https://api.openai.com/v1#fragment",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_official_base_url(url)

    def test_only_allowlisted_models_are_accepted(self):
        OpenAIAdapterConfig(model="gpt-6-luna")
        with self.assertRaisesRegex(ValueError, "allowlist"):
            OpenAIAdapterConfig(model="third-party-model")

    def test_request_plan_uses_responses_api_and_no_secret(self):
        adapter = OpenAIResponsesAdapter()
        plan = adapter.prepare("你好", instructions="你是总指挥")
        body = json.loads(plan.body_json)
        self.assertEqual(plan.method, "POST")
        self.assertEqual(plan.url, OFFICIAL_BASE_URL + "/responses")
        self.assertEqual(body["model"], "gpt-6-luna")
        self.assertEqual(body["input"], "你好")
        self.assertEqual(body["instructions"], "你是总指挥")
        self.assertEqual(body["store"], False)
        self.assertNotIn("Authorization", plan.headers)
        self.assertNotIn("api_key", body)
        self.assertEqual(plan.headers["Content-Type"], "application/json")

    def test_prompt_and_instruction_length_are_limited(self):
        adapter = OpenAIResponsesAdapter(OpenAIAdapterConfig(max_input_chars=4))
        with self.assertRaisesRegex(ValueError, "character limit"):
            adapter.prepare("123", instructions="456")
        self.assertEqual(adapter.requests_prepared, 0)

    def test_empty_prompt_is_rejected(self):
        with self.assertRaises(ValueError):
            OpenAIResponsesAdapter().prepare("  ")

    def test_request_budget_counts_only_prepared_plans(self):
        adapter = OpenAIResponsesAdapter(OpenAIAdapterConfig(max_requests=1))
        adapter.prepare("one")
        self.assertEqual(adapter.requests_prepared, 1)
        with self.assertRaisesRegex(RuntimeError, "budget exhausted"):
            adapter.prepare("two")

    def test_send_is_hard_disabled(self):
        adapter = OpenAIResponsesAdapter()
        plan = adapter.prepare("offline only")
        with self.assertRaisesRegex(RuntimeError, "transport is disabled"):
            adapter.send(plan)

    def test_all_allowlisted_models_are_official_documented_ids(self):
        for model in ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna"):
            with self.subTest(model=model):
                self.assertEqual(OpenAIAdapterConfig(model=model).model, model)

    def test_ambiguous_paths_and_whitespace_urls_are_rejected(self):
        for url in (
            "https://api.openai.com/v1//",
            "https://api.openai.com/v1/../v1",
            " https://api.openai.com/v1",
            "https://api.openai.com/v1 ",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_official_base_url(url)

    def test_invalid_output_token_and_timeout_limits_are_rejected(self):
        with self.assertRaises(ValueError):
            OpenAIAdapterConfig(max_output_tokens=0)
        with self.assertRaises(ValueError):
            OpenAIAdapterConfig(timeout_seconds=121)


if __name__ == "__main__":
    unittest.main()
