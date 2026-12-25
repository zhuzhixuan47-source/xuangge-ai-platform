import unittest

from xg_platform.model_provider import MockProvider, ProviderConfig, ProviderManager


class ModelProviderTests(unittest.TestCase):
    def test_mock_provider_is_offline_and_returns_metadata(self):
        manager = ProviderManager()
        result = manager.generate("测试任务", system_prompt="你是总指挥")
        self.assertIn("测试任务", result.text)
        self.assertEqual(result.provider, "mock")
        self.assertEqual(result.model, "mock-v1")
        self.assertGreater(result.usage["input_chars"], 0)

    def test_request_budget_is_enforced(self):
        manager = ProviderManager(ProviderConfig(max_requests=2))
        manager.generate("one")
        manager.generate("two")
        self.assertEqual(manager.budget_status(), {"limit": 2, "used": 2, "remaining": 0})
        with self.assertRaisesRegex(RuntimeError, "budget exhausted"):
            manager.generate("three")

    def test_unknown_real_provider_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Only the local mock"):
            ProviderConfig(provider="openai")

    def test_prompt_size_is_limited_before_call(self):
        manager = ProviderManager(ProviderConfig(max_prompt_chars=3))
        with self.assertRaisesRegex(ValueError, "character limit"):
            manager.generate("1234")
        self.assertEqual(manager.requests_used, 0)

    def test_empty_prompt_is_rejected(self):
        with self.assertRaises(ValueError):
            ProviderManager().generate("  ")

    def test_output_is_capped(self):
        config = ProviderConfig(max_output_chars=8)
        result = MockProvider(config).generate("a longer prompt")
        self.assertLessEqual(len(result.text), 8)
        self.assertEqual(result.usage["output_chars"], 8)

    def test_invalid_budget_configuration_is_rejected(self):
        with self.assertRaises(ValueError):
            ProviderConfig(max_requests=0)

    def test_system_prompt_is_included_in_combined_input_limit(self):
        manager = ProviderManager(ProviderConfig(max_prompt_chars=5))
        with self.assertRaisesRegex(ValueError, "Combined prompt"):
            manager.generate("abc", system_prompt="def")
        self.assertEqual(manager.requests_used, 0)

    def test_non_string_system_prompt_is_rejected_before_provider_call(self):
        manager = ProviderManager()
        with self.assertRaisesRegex(ValueError, "system_prompt"):
            manager.generate("valid", system_prompt=None)
        self.assertEqual(manager.requests_used, 0)

    def test_mock_usage_counts_system_and_user_prompt(self):
        result = ProviderManager().generate("abc", system_prompt="xy")
        self.assertEqual(result.usage["input_chars"], len("xy\nabc"))

    def test_provider_response_must_match_response_contract(self):
        class InvalidProvider:
            def generate(self, prompt, *, system_prompt=""):
                return {"text": "not a ModelResponse"}
        manager = ProviderManager(provider=InvalidProvider())
        with self.assertRaisesRegex(TypeError, "invalid response"):
            manager.generate("valid")
        self.assertEqual(manager.requests_used, 1)


if __name__ == "__main__":
    unittest.main()
