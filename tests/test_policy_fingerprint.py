import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from xg_platform.cost_guard import CostPolicy, PriceSnapshot
from xg_platform.offline_model_gateway import GatewayPolicy
from xg_platform.policy_fingerprint import (
    PolicyConfigurationMismatch, bind_policy_fingerprint, build_policy_fingerprint,
)


class PolicyFingerprintTests(unittest.TestCase):
    def setUp(self):
        self.cost = CostPolicy(Decimal("0.01"), Decimal("0.02"), Decimal("0.1"), 30)
        self.gateway = GatewayPolicy(20, 2, 12000)
        self.price = PriceSnapshot(
            "mock-v1", Decimal("1"), Decimal("2"), "v1",
            "https://example.com/prices", "2026-12-18",
        )

    def fingerprint(self, **kwargs):
        args = {
            "cost_policy": self.cost,
            "gateway_policy": self.gateway,
            "price": self.price,
            "ledger_database": Path(tempfile.gettempdir()) / "ledger.sqlite3",
        }
        args.update(kwargs)
        return build_policy_fingerprint(**args)

    def test_same_configuration_has_stable_fingerprint(self):
        self.assertEqual(self.fingerprint(), self.fingerprint())

    def test_cost_limit_change_changes_fingerprint(self):
        changed = CostPolicy(Decimal("0.02"), Decimal("0.02"), Decimal("0.1"), 30)
        self.assertNotEqual(
            self.fingerprint(), self.fingerprint(cost_policy=changed)
        )

    def test_gateway_limit_change_changes_fingerprint(self):
        changed = GatewayPolicy(19, 2, 12000)
        self.assertNotEqual(
            self.fingerprint(), self.fingerprint(gateway_policy=changed)
        )

    def test_price_snapshot_change_changes_fingerprint(self):
        changed = PriceSnapshot(
            "mock-v1", Decimal("1"), Decimal("3"), "v1",
            "https://example.com/prices", "2026-12-18",
        )
        self.assertNotEqual(self.fingerprint(), self.fingerprint(price=changed))

    def test_ledger_identity_change_changes_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            changed = Path(tmp) / "ledger.sqlite3"
            self.assertNotEqual(
                self.fingerprint(), self.fingerprint(ledger_database=changed)
            )

    def test_unsupported_accounting_window_is_rejected(self):
        with self.assertRaises(ValueError):
            self.fingerprint(utc_window="local-day")

    def test_invalid_schema_version_is_rejected(self):
        with self.assertRaises(ValueError):
            self.fingerprint(ledger_schema_version=0)

    def test_ledger_binding_rejects_policy_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.sqlite3"
            first = self.fingerprint(ledger_database=ledger)
            bind_policy_fingerprint(ledger, first)
            changed = self.fingerprint(
                ledger_database=ledger,
                gateway_policy=GatewayPolicy(19, 2, 12000),
            )
            with self.assertRaises(PolicyConfigurationMismatch):
                bind_policy_fingerprint(ledger, changed)

    def test_ledger_binding_accepts_same_configuration_after_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.sqlite3"
            fingerprint = self.fingerprint(ledger_database=ledger)
            bind_policy_fingerprint(ledger, fingerprint)
            bind_policy_fingerprint(ledger, fingerprint)


if __name__ == "__main__":
    unittest.main()
