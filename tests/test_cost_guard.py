import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from xg_platform.cost_guard import CostBudgetExceeded, CostLedger, CostPolicy, PriceSnapshot, DuplicateRequestError


class CostGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "costs.sqlite3"
        self.price = PriceSnapshot(
            model="gpt-6-luna", input_usd_per_million=Decimal("1"),
            output_usd_per_million=Decimal("2"), version="test-price-v1",
            source_url="https://example.com/prices", verified_at="2026-12-18",
        )
        self.policy = CostPolicy(
            per_request_usd=Decimal("0.01"), daily_usd=Decimal("0.02"),
            monthly_usd=Decimal("0.1"), max_price_age_days=30,
        )
        self.now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)

    def test_reserve_then_settle_actual_usage(self):
        ledger = CostLedger(self.db, self.policy)
        request_id = ledger.reserve(
            self.price, max_input_tokens=1000, max_output_tokens=1000, now=self.now
        )
        actual = ledger.settle(request_id, self.price, input_tokens=100, output_tokens=200)
        self.assertEqual(actual, Decimal("0.0005"))
        self.assertEqual(ledger.summary()["charged_usd"], "0.0005")
        self.assertEqual(ledger.summary()["reserved_usd"], "0")

    def test_per_request_limit_is_checked_before_reservation(self):
        ledger = CostLedger(self.db, self.policy)
        with self.assertRaisesRegex(CostBudgetExceeded, "per-request"):
            ledger.reserve(self.price, max_input_tokens=5000, max_output_tokens=5000, now=self.now)
        self.assertEqual(ledger.summary()["entries"], 0)

    def test_daily_limit_counts_active_reservations(self):
        ledger = CostLedger(self.db, self.policy)
        for _ in range(4):
            ledger.reserve(self.price, max_input_tokens=5000, max_output_tokens=0, now=self.now)
        with self.assertRaisesRegex(CostBudgetExceeded, "daily"):
            ledger.reserve(self.price, max_input_tokens=5000, max_output_tokens=0, now=self.now)

    def test_monthly_limit_counts_prior_charges(self):
        policy = CostPolicy(Decimal("0.01"), Decimal("0.02"), Decimal("0.006"))
        ledger = CostLedger(self.db, policy)
        request_id = ledger.reserve(
            self.price, max_input_tokens=5000, max_output_tokens=0, now=self.now
        )
        ledger.settle(request_id, self.price, input_tokens=5000, output_tokens=0)
        with self.assertRaisesRegex(CostBudgetExceeded, "monthly"):
            ledger.reserve(self.price, max_input_tokens=5000, max_output_tokens=0, now=self.now)

    def test_actual_usage_cannot_exceed_reserved_maximum(self):
        ledger = CostLedger(self.db, self.policy)
        request_id = ledger.reserve(
            self.price, max_input_tokens=100, max_output_tokens=100, now=self.now
        )
        with self.assertRaisesRegex(CostBudgetExceeded, "exceeded reserved"):
            ledger.settle(request_id, self.price, input_tokens=1000, output_tokens=1000)
        self.assertEqual(len(ledger.pending()), 1)

    def test_release_requires_proof_request_was_not_sent(self):
        ledger = CostLedger(self.db, self.policy)
        request_id = ledger.reserve(
            self.price, max_input_tokens=100, max_output_tokens=100, now=self.now
        )
        with self.assertRaises(PermissionError):
            ledger.release(request_id)
        ledger.release(request_id, confirmed_not_sent=True)
        self.assertEqual(ledger.summary()["reserved_usd"], "0")

    def test_price_snapshot_must_match_reservation(self):
        ledger = CostLedger(self.db, self.policy)
        request_id = ledger.reserve(
            self.price, max_input_tokens=100, max_output_tokens=100, now=self.now
        )
        other = PriceSnapshot(
            model="gpt-6-luna", input_usd_per_million=Decimal("1"),
            output_usd_per_million=Decimal("2"), version="other",
            source_url="https://example.com/prices", verified_at="2026-12-18",
        )
        with self.assertRaisesRegex(ValueError, "does not match"):
            ledger.settle(request_id, other, input_tokens=1, output_tokens=1)

    def test_same_version_with_changed_price_is_rejected(self):
        ledger = CostLedger(self.db, self.policy)
        request_id = ledger.reserve(
            self.price, max_input_tokens=1000, max_output_tokens=1000, now=self.now
        )
        tampered = PriceSnapshot(
            model="gpt-6-luna", input_usd_per_million=Decimal("0.01"),
            output_usd_per_million=Decimal("0.02"), version="test-price-v1",
            source_url="https://example.com/prices", verified_at="2026-12-18",
        )
        with self.assertRaisesRegex(ValueError, "does not match"):
            ledger.settle(request_id, tampered, input_tokens=1, output_tokens=1)

    def test_negative_or_non_integer_usage_is_rejected(self):
        ledger = CostLedger(self.db, self.policy)
        request_id = ledger.reserve(
            self.price, max_input_tokens=100, max_output_tokens=100, now=self.now
        )
        with self.assertRaises(ValueError):
            ledger.settle(request_id, self.price, input_tokens=-1, output_tokens=0)
        with self.assertRaises(ValueError):
            ledger.settle(request_id, self.price, input_tokens=True, output_tokens=0)

    def test_stale_price_is_rejected_before_reservation(self):
        ledger = CostLedger(self.db, self.policy)
        stale = PriceSnapshot(
            model="gpt-6-luna", input_usd_per_million=Decimal("1"),
            output_usd_per_million=Decimal("2"), version="old",
            source_url="https://example.com/prices", verified_at="2026-10-01",
        )
        with self.assertRaisesRegex(ValueError, "stale"):
            ledger.reserve(stale, max_input_tokens=100, max_output_tokens=100, now=self.now)
        self.assertEqual(ledger.summary()["entries"], 0)

    def test_future_price_timestamp_is_rejected(self):
        ledger = CostLedger(self.db, self.policy)
        future = PriceSnapshot(
            model="gpt-6-luna", input_usd_per_million=Decimal("1"),
            output_usd_per_million=Decimal("2"), version="future",
            source_url="https://example.com/prices", verified_at="2026-12-20",
        )
        with self.assertRaisesRegex(ValueError, "future"):
            ledger.reserve(future, max_input_tokens=100, max_output_tokens=100, now=self.now)

    def test_pending_reservation_survives_ledger_reopen(self):
        ledger = CostLedger(self.db, self.policy)
        request_id = ledger.reserve(
            self.price, max_input_tokens=1000, max_output_tokens=1000, now=self.now
        )
        reopened = CostLedger(self.db, self.policy)
        self.assertEqual(reopened.pending()[0]["id"], request_id)
        self.assertEqual(reopened.summary()["pending"], 1)

    def test_idempotency_key_blocks_duplicate_after_reopen(self):
        ledger = CostLedger(self.db, self.policy)
        request_id = ledger.reserve(
            self.price, max_input_tokens=100, max_output_tokens=100,
            now=self.now, idempotency_key="task-42-attempt-1"
        )
        reopened = CostLedger(self.db, self.policy)
        with self.assertRaises(DuplicateRequestError):
            reopened.reserve(
                self.price, max_input_tokens=100, max_output_tokens=100,
                now=self.now, idempotency_key="task-42-attempt-1"
            )
        self.assertEqual(reopened.pending()[0]["id"], request_id)
        self.assertEqual(reopened.summary()["entries"], 1)

    def test_request_slots_persist_after_reopen_and_reset_at_utc_day(self):
        ledger = CostLedger(self.db, self.policy)
        self.assertEqual(ledger.consume_request_slot(limit=2, now=self.now), 1)
        reopened = CostLedger(self.db, self.policy)
        self.assertEqual(reopened.request_usage(now=self.now), 1)
        self.assertEqual(reopened.consume_request_slot(limit=2, now=self.now), 2)
        with self.assertRaisesRegex(CostBudgetExceeded, "request-count"):
            reopened.consume_request_slot(limit=2, now=self.now)
        next_day = datetime(2026, 12, 19, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(reopened.request_usage(now=next_day), 0)
        self.assertEqual(reopened.consume_request_slot(limit=2, now=next_day), 1)

    def test_request_slot_limit_is_atomic_across_threads(self):
        ledger = CostLedger(self.db, self.policy)
        successes = []
        failures = []
        import threading
        def consume():
            try:
                successes.append(ledger.consume_request_slot(limit=3, now=self.now))
            except CostBudgetExceeded:
                failures.append(True)
        threads = [threading.Thread(target=consume) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(successes), 3)
        self.assertEqual(len(failures), 9)
        self.assertEqual(ledger.request_usage(now=self.now), 3)

    def test_legacy_schema_migrates_idempotency_and_usage_tables(self):
        import sqlite3
        db = sqlite3.connect(self.db)
        try:
            db.execute("""CREATE TABLE cost_entries (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, model TEXT NOT NULL,
                price_version TEXT NOT NULL, reserved_usd TEXT NOT NULL,
                charged_usd TEXT NOT NULL DEFAULT '0', input_tokens INTEGER,
                output_tokens INTEGER, status TEXT NOT NULL
            )""")
            db.commit()
        finally:
            db.close()
        migrated = CostLedger(self.db, self.policy)
        db = sqlite3.connect(self.db)
        try:
            columns = {row[1] for row in db.execute("PRAGMA table_info(cost_entries)")}
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            db.close()
        self.assertIn("price_fingerprint", columns)
        self.assertIn("idempotency_key", columns)
        self.assertIn("gateway_request_usage", tables)
        self.assertEqual(migrated.request_usage(now=self.now), 0)


if __name__ == "__main__":
    unittest.main()
