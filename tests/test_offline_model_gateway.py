import tempfile
import threading
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from xg_platform.cost_guard import CostBudgetExceeded, CostLedger, CostPolicy, PriceSnapshot
from xg_platform.model_provider import MockProvider, ProviderConfig
from xg_platform.offline_model_gateway import (
    GatewayAccountingError, GatewayBudgetError, GatewayBusyError,
    GatewayExecutionError, GatewayPolicy, GatewayUsage, OfflineModelGateway,
)
from xg_platform.policy_fingerprint import PolicyConfigurationMismatch


def make_mock_provider(behavior=None):
    provider = MockProvider(ProviderConfig())
    provider.calls = 0
    original = provider.generate

    def wrapped(prompt, *, system_prompt=""):
        provider.calls += 1
        if behavior is not None:
            return behavior(original, prompt, system_prompt)
        return original(prompt, system_prompt=system_prompt)

    provider.generate = wrapped
    return provider


class OfflineModelGatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        verified_at = datetime.now(timezone.utc).isoformat()
        self.price = PriceSnapshot(
            model="mock-v1", input_usd_per_million=Decimal("1"),
            output_usd_per_million=Decimal("2"), version="offline-test-v1",
            source_url="https://example.com/offline-pricing", verified_at=verified_at,
        )

    def make_gateway(self, provider=None, *, policy=None, per_request="0.01"):
        provider = provider or make_mock_provider()
        ledger = CostLedger(
            Path(self.temp.name) / f"ledger-{id(provider)}.sqlite3",
            CostPolicy(Decimal(per_request), Decimal("0.1"), Decimal("1")),
        )
        return OfflineModelGateway(provider, ledger, self.price, policy), provider, ledger

    def generate(self, gateway, *, max_input=1000, max_output=1000, usage=None):
        return gateway.generate(
            "hello",
            max_input_tokens=max_input,
            max_output_tokens=max_output,
            simulated_usage=usage or GatewayUsage(100, 200),
        )

    def test_reserves_before_provider_and_settles_after(self):
        gateway, provider, ledger = self.make_gateway()
        result = self.generate(gateway)
        self.assertIn("[MOCK:", result.response.text)
        self.assertEqual(result.charged_usd, Decimal("0.0005"))
        self.assertEqual(provider.calls, 1)
        self.assertEqual(gateway.requests_started, 1)
        self.assertEqual(ledger.summary()["pending"], 0)

    def test_budget_rejection_happens_before_provider(self):
        gateway, provider, ledger = self.make_gateway(per_request="0.0001")
        with self.assertRaises(CostBudgetExceeded):
            self.generate(gateway)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(gateway.requests_started, 0)
        self.assertEqual(ledger.summary()["entries"], 0)

    def test_prompt_limit_rejects_before_reservation(self):
        gateway, provider, ledger = self.make_gateway(
            policy=GatewayPolicy(max_prompt_chars=4)
        )
        with self.assertRaisesRegex(ValueError, "character limit"):
            self.generate(gateway)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(ledger.summary()["entries"], 0)

    def test_request_count_limit_is_enforced(self):
        gateway, provider, ledger = self.make_gateway(
            policy=GatewayPolicy(max_requests=1)
        )
        self.generate(gateway)
        with self.assertRaises(GatewayBudgetError):
            self.generate(gateway)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(ledger.summary()["entries"], 2)
        self.assertEqual(ledger.summary()["pending"], 0)

    def test_provider_failure_releases_only_offline_reservation(self):
        def fail(original, prompt, system_prompt):
            raise TimeoutError("simulated offline timeout")
        provider = make_mock_provider(fail)
        gateway, _, ledger = self.make_gateway(provider)
        with self.assertRaises(GatewayExecutionError) as caught:
            self.generate(gateway)
        self.assertEqual(caught.exception.assessment.kind.value, "timeout")
        self.assertFalse(caught.exception.assessment.retry_allowed_now)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(ledger.summary()["pending"], 0)
        self.assertEqual(ledger.summary()["reserved_usd"], "0")

    def test_accounting_failure_keeps_reservation_pending(self):
        gateway, provider, ledger = self.make_gateway()
        with self.assertRaises(GatewayAccountingError):
            self.generate(
                gateway, max_input=10, max_output=10,
                usage=GatewayUsage(1000, 1000),
            )
        self.assertEqual(provider.calls, 1)
        self.assertEqual(ledger.summary()["pending"], 1)

    def test_concurrency_limit_rejects_second_request(self):
        entered = threading.Event()
        release = threading.Event()

        def block(original, prompt, system_prompt):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("test release timed out")
            return original(prompt, system_prompt=system_prompt)

        provider = make_mock_provider(block)
        gateway, _, ledger = self.make_gateway(
            provider,
            policy=GatewayPolicy(max_concurrent_requests=1),
        )
        errors = []

        def first_call():
            try:
                self.generate(gateway)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=first_call)
        worker.start()
        self.assertTrue(entered.wait(2))
        with self.assertRaises(GatewayBusyError):
            self.generate(gateway)
        release.set()
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(provider.calls, 1)
        self.assertEqual(ledger.summary()["pending"], 0)

    def test_non_mock_provider_is_rejected(self):
        class FakeProvider:
            def generate(self, prompt, *, system_prompt=""):
                raise AssertionError("must never be called")
        with self.assertRaisesRegex(ValueError, "exact MockProvider"):
            OfflineModelGateway(
                FakeProvider(),  # type: ignore[arg-type]
                CostLedger(
                    Path(self.temp.name) / "bad.sqlite3",
                    CostPolicy(Decimal("0.01"), Decimal("0.1"), Decimal("1")),
                ),
                self.price,
            )

    def test_mock_subclass_is_rejected_to_prevent_provider_override(self):
        class UnsafeMockSubclass(MockProvider):
            def generate(self, prompt, *, system_prompt=""):
                raise AssertionError("override must never be called")
        with self.assertRaisesRegex(ValueError, "exact MockProvider"):
            OfflineModelGateway(
                UnsafeMockSubclass(ProviderConfig()),
                CostLedger(
                    Path(self.temp.name) / "subclass.sqlite3",
                    CostPolicy(Decimal("0.01"), Decimal("0.1"), Decimal("1")),
                ),
                self.price,
            )

    def test_invalid_usage_is_rejected_before_reservation(self):
        gateway, provider, ledger = self.make_gateway()
        with self.assertRaisesRegex(ValueError, "non-negative integers"):
            self.generate(gateway, usage=GatewayUsage(-1, 0))
        self.assertEqual(provider.calls, 0)
        self.assertEqual(ledger.summary()["entries"], 0)

    def test_duplicate_idempotency_key_does_not_call_provider_twice(self):
        from xg_platform.cost_guard import DuplicateRequestError
        gateway, provider, ledger = self.make_gateway()
        kwargs = dict(
            prompt="hello", max_input_tokens=1000, max_output_tokens=1000,
            simulated_usage=GatewayUsage(100, 200),
            idempotency_key="commander-task-99",
        )
        gateway.generate(**kwargs)
        with self.assertRaises(DuplicateRequestError):
            gateway.generate(**kwargs)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(ledger.summary()["entries"], 1)
        self.assertEqual(ledger.summary()["pending"], 0)

    def test_daily_request_limit_survives_gateway_recreation(self):
        gateway, provider, ledger = self.make_gateway(policy=GatewayPolicy(max_requests=1))
        self.generate(gateway)
        reopened_ledger = CostLedger(
            ledger.database,
            CostPolicy(Decimal("0.01"), Decimal("0.1"), Decimal("1")),
        )
        second_provider = make_mock_provider()
        reopened_gateway = OfflineModelGateway(
            second_provider, reopened_ledger, self.price,
            GatewayPolicy(max_requests=1),
        )
        with self.assertRaises(GatewayBudgetError):
            self.generate(reopened_gateway)
        self.assertEqual(second_provider.calls, 0)
        self.assertEqual(reopened_gateway.budget_status()["used"], 1)
        self.assertEqual(reopened_ledger.summary()["entries"], 2)
        self.assertEqual(reopened_ledger.summary()["pending"], 0)

    def test_same_ledger_rejects_changed_gateway_policy(self):
        gateway, provider, ledger = self.make_gateway(policy=GatewayPolicy(max_requests=2))
        other_provider = make_mock_provider()
        with self.assertRaises(PolicyConfigurationMismatch):
            OfflineModelGateway(
                other_provider, ledger, self.price,
                GatewayPolicy(max_requests=3),
            )
        self.assertEqual(other_provider.calls, 0)


if __name__ == "__main__":
    unittest.main()
