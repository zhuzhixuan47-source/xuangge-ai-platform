import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from xg_platform.cost_guard import CostBudgetExceeded, CostLedger, CostPolicy, PriceSnapshot
from xg_platform.guarded_mock import GuardedMockFlow, MockUsage
from xg_platform.model_provider import MockProvider, ProviderConfig


class CountingMockProvider(MockProvider):
    def __init__(self):
        super().__init__(ProviderConfig())
        self.calls = 0

    def generate(self, prompt, *, system_prompt=""):
        self.calls += 1
        return super().generate(prompt, system_prompt=system_prompt)


class GuardedMockTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.price = PriceSnapshot(
            model="gpt-6-luna", input_usd_per_million=Decimal("1"),
            output_usd_per_million=Decimal("2"), version="mock-test-v1",
            source_url="https://example.com/mock-pricing", verified_at="2026-12-17",
        )

    def test_budget_is_reserved_before_mock_provider_call(self):
        provider = CountingMockProvider()
        ledger = CostLedger(
            Path(self.temp.name) / "ledger.sqlite3",
            CostPolicy(Decimal("0.01"), Decimal("0.01"), Decimal("0.1")),
        )
        flow = GuardedMockFlow(provider, ledger, self.price)
        response, charge = flow.generate(
            "hello", max_input_tokens=1000, max_output_tokens=1000,
            simulated_usage=MockUsage(100, 200),
        )
        self.assertIn("[MOCK:", response.text)
        self.assertEqual(charge, Decimal("0.0005"))
        self.assertEqual(provider.calls, 1)
        self.assertEqual(ledger.summary()["charged_usd"], "0.0005")

    def test_budget_rejection_happens_before_provider_call(self):
        provider = CountingMockProvider()
        ledger = CostLedger(
            Path(self.temp.name) / "ledger.sqlite3",
            CostPolicy(Decimal("0.0001"), Decimal("0.01"), Decimal("0.1")),
        )
        flow = GuardedMockFlow(provider, ledger, self.price)
        with self.assertRaises(CostBudgetExceeded):
            flow.generate(
                "hello", max_input_tokens=1000, max_output_tokens=1000,
                simulated_usage=MockUsage(10, 10),
            )
        self.assertEqual(provider.calls, 0)
        self.assertEqual(ledger.summary()["entries"], 0)

    def test_mock_exception_releases_reservation_as_not_sent(self):
        provider = CountingMockProvider()
        ledger = CostLedger(
            Path(self.temp.name) / "ledger.sqlite3",
            CostPolicy(Decimal("0.01"), Decimal("0.01"), Decimal("0.1")),
        )
        flow = GuardedMockFlow(provider, ledger, self.price)
        with self.assertRaises(ValueError):
            flow.generate(
                "", max_input_tokens=100, max_output_tokens=100,
                simulated_usage=MockUsage(1, 1),
            )
        self.assertEqual(ledger.summary()["reserved_usd"], "0")
        self.assertEqual(ledger.summary()["pending"], 0)

    def test_real_or_unconfigured_provider_is_rejected(self):
        class NotAMock:
            def generate(self, prompt, *, system_prompt=""):
                raise AssertionError("must not be called")
        ledger = CostLedger(
            Path(self.temp.name) / "ledger.sqlite3",
            CostPolicy(Decimal("0.01"), Decimal("0.01"), Decimal("0.1")),
        )
        with self.assertRaisesRegex(ValueError, "MockProvider"):
            GuardedMockFlow(NotAMock(), ledger, self.price)


if __name__ == "__main__":
    unittest.main()

