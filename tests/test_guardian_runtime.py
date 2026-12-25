import tempfile
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

from xg_platform.guardian_ledger import GuardianLedger, OSAdapterEvidence
from xg_platform.guardian_runtime import (
    GuardianRecoverySupervisor, GuardianRuntimeError, GuardianRuntimeState,
)

ADAPTER = "test-guardian-adapter"
KEY = b"G" * 48
REQ = "c" * 32
ARGS = "1" * 64
POLICY = "2" * 64
RESOURCES = ("worker_terminated", "pipe_closed", "job_closed", "worker_handles_closed")


class FakeOSAdapter:
    def __init__(self, ledger, *, fail_count=0, invalid=False):
        self.ledger = ledger
        self.fail_count = fail_count
        self.invalid = invalid
        self.calls = 0

    def reconcile_closed_resources(self, request):
        self.calls += 1
        if self.fail_count:
            self.fail_count -= 1
            raise RuntimeError("injected OS reconciliation failure")
        generation = self.ledger.current_recovery_generation()
        bundle = {kind: OSAdapterEvidence.sign(
            adapter_id=ADAPTER, request_id=request.request_id,
            recovery_generation=generation, kind=kind, observed_value="CLOSED",
            key=(b"X" * 48 if self.invalid else KEY),
        ) for kind in RESOURCES}
        return bundle


class GuardianRecoverySupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "guardian.sqlite3"
        self.ledger = GuardianLedger(
            self.path, max_active_requests=4, trusted_os_adapter_keys={ADAPTER: KEY}
        )

    def prepare_open_request(self):
        return self.ledger.prepare(
            request_id=REQ, handler_id="echo", gateway_pid=4000,
            gateway_sid="S-1-5-80-111-222-333-444-555",
            arguments_sha256=ARGS, policy_fingerprint=POLICY,
        )[0]

    def test_not_persisted_quarantine_latches_durable_fence_across_supervisor_restart(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.latch_quarantine_failure("quarantine_persistence=NOT_PERSISTED:OSError")
        self.assertEqual(supervisor.state, GuardianRuntimeState.FENCED)
        self.assertFalse(supervisor.accepting_requests)
        self.assertTrue(self.ledger.quarantine_fence_active())
        restarted = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        self.assertEqual(restarted.state, GuardianRuntimeState.FENCED)
        with self.assertRaisesRegex(GuardianRuntimeError, "explicit recovery and audit"):
            restarted.start()
        with self.assertRaisesRegex(GuardianRuntimeError, "durable quarantine fence"):
            restarted.retry_reconciliation()
        self.assertFalse(restarted.accepting_requests)
        events = self.ledger.quarantine_fence_events()
        self.assertEqual(events[-1][0], "LATCH")

    def test_callback_failure_does_not_skip_durable_quarantine_latch(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.set_fence_callback(lambda: (_ for _ in ()).throw(RuntimeError("host notification failed")))
        with self.assertRaisesRegex(GuardianRuntimeError, "durable quarantine latch was persisted"):
            supervisor.latch_quarantine_failure("callback failed during runtime quarantine")
        self.assertEqual(supervisor.state, GuardianRuntimeState.FENCED)
        self.assertFalse(supervisor.accepting_requests)
        self.assertTrue(self.ledger.quarantine_fence_active())
        self.assertTrue(supervisor._quarantine_fence_durable)
        self.assertEqual(self.ledger.quarantine_fence_events()[-1][0], "LATCH")

    def test_callback_and_durable_latch_failures_are_both_preserved(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.set_fence_callback(lambda: (_ for _ in ()).throw(RuntimeError("callback failed")))
        original = self.ledger.latch_quarantine_fence
        self.ledger.latch_quarantine_fence = lambda reason: (_ for _ in ()).throw(OSError("ledger failed"))
        try:
            with self.assertRaises(ExceptionGroup) as caught:
                supervisor.latch_quarantine_failure("both failure paths")
        finally:
            self.ledger.latch_quarantine_fence = original
        self.assertEqual(len(caught.exception.exceptions), 2)
        self.assertIsInstance(caught.exception.exceptions[0], RuntimeError)
        self.assertIsInstance(caught.exception.exceptions[1], OSError)
        self.assertEqual(supervisor.state, GuardianRuntimeState.FENCED)
        self.assertFalse(supervisor._quarantine_fence_durable)
    def test_independent_latch_write_failure_keeps_current_supervisor_fenced(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        original = self.ledger.latch_quarantine_fence
        self.ledger.latch_quarantine_fence = lambda reason: (_ for _ in ()).throw(OSError("ledger unavailable"))
        with self.assertRaisesRegex(OSError, "ledger unavailable"):
            supervisor.latch_quarantine_failure("NOT_PERSISTED")
        self.ledger.latch_quarantine_fence = original
        self.assertEqual(supervisor.state, GuardianRuntimeState.FENCED)
        with self.assertRaisesRegex(GuardianRuntimeError, "explicit recovery and audit"):
            supervisor.start()
        self.assertFalse(supervisor.accepting_requests)

    def test_repeated_latch_write_failure_preserves_prior_durable_confirmation(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.latch_quarantine_failure("first durable latch")
        self.assertTrue(supervisor._quarantine_fence_durable)
        original = self.ledger.latch_quarantine_fence
        self.ledger.latch_quarantine_fence = lambda reason: (_ for _ in ()).throw(OSError("later append failed"))
        try:
            with self.assertRaisesRegex(OSError, "later append failed"):
                supervisor.latch_quarantine_failure("second latch attempt")
        finally:
            self.ledger.latch_quarantine_fence = original
        self.assertEqual(supervisor.state, GuardianRuntimeState.FENCED)
        self.assertTrue(supervisor._quarantine_fence_durable)
        self.assertTrue(self.ledger.quarantine_fence_active())

    def test_concurrent_latch_calls_serialize_callback_and_ledger_events(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        guard = threading.Lock()
        active = 0
        max_active = 0
        calls = []
        def callback():
            nonlocal active, max_active
            with guard:
                active += 1
                max_active = max(max_active, active)
                calls.append(threading.get_ident())
            time.sleep(0.03)
            with guard:
                active -= 1
        supervisor.set_fence_callback(callback)
        errors = []
        threads = [threading.Thread(target=lambda n=n: _capture(lambda: supervisor.latch_quarantine_failure(f"parallel-{n}"), errors), daemon=True) for n in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(3)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 2)
        self.assertEqual(max_active, 1)
        self.assertEqual([event[0] for event in self.ledger.quarantine_fence_events()], ["LATCH", "LATCH"])
        self.assertEqual(supervisor.state, GuardianRuntimeState.FENCED)
        self.assertTrue(supervisor._quarantine_fence_durable)
    def test_quarantine_fence_clears_only_with_explicit_audit_record(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.latch_quarantine_failure("NOT_PERSISTED")
        with self.assertRaises(ValueError):
            supervisor.clear_quarantine_fence_after_audit("short")
        self.assertTrue(self.ledger.quarantine_fence_active())
        with self.assertRaisesRegex(Exception, "matching durable recovery audit"):
            supervisor.clear_quarantine_fence_after_audit("audit-record-20261219-001")
        supervisor.record_quarantine_recovery_audit("audit-record-20261219-001", "a"*64)
        with closing(self.ledger._connect()) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE guardian_quarantine_recovery_audits SET evidence_sha256=? WHERE audit_record_id=?",("b"*64,"audit-record-20261219-001"))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM guardian_quarantine_recovery_audits WHERE audit_record_id=?",("audit-record-20261219-001",))
        supervisor.clear_quarantine_fence_after_audit("audit-record-20261219-001")
        self.assertFalse(self.ledger.quarantine_fence_active())
        self.assertEqual(supervisor.state, GuardianRuntimeState.STOPPED)
        self.assertEqual(self.ledger.quarantine_fence_events()[-1][0], "CLEAR_AFTER_AUDIT")

    def test_old_audit_cannot_clear_a_newer_quarantine_latch(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.latch_quarantine_failure("first quarantine event")
        supervisor.record_quarantine_recovery_audit("audit-record-first-0001", "a" * 64)
        supervisor.latch_quarantine_failure("new quarantine after audit")
        with self.assertRaisesRegex(Exception, "latest quarantine latch"):
            supervisor.clear_quarantine_fence_after_audit("audit-record-first-0001")
        self.assertTrue(self.ledger.quarantine_fence_active())
        self.assertEqual(supervisor.state, GuardianRuntimeState.FENCED)
        supervisor.record_quarantine_recovery_audit("audit-record-second-0002", "b" * 64)
        supervisor.clear_quarantine_fence_after_audit("audit-record-second-0002")
        self.assertFalse(self.ledger.quarantine_fence_active())
        self.assertEqual(supervisor.state, GuardianRuntimeState.STOPPED)

    def test_clear_and_new_latch_are_serialized_on_one_supervisor(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.latch_quarantine_failure("before concurrent clear")
        supervisor.record_quarantine_recovery_audit("audit-record-concurrency-01", "c" * 64)
        entered = threading.Event()
        release = threading.Event()
        original_clear = self.ledger.clear_quarantine_fence_after_audit
        def blocked_clear(audit_id):
            entered.set()
            if not release.wait(3):
                raise TimeoutError("test release timed out")
            return original_clear(audit_id)
        self.ledger.clear_quarantine_fence_after_audit = blocked_clear
        errors = []
        clear_thread = threading.Thread(target=lambda: _capture(lambda: supervisor.clear_quarantine_fence_after_audit("audit-record-concurrency-01"), errors), daemon=True)
        latch_thread = threading.Thread(target=lambda: _capture(lambda: supervisor.latch_quarantine_failure("latch racing explicit clear"), errors), daemon=True)
        try:
            clear_thread.start()
            self.assertTrue(entered.wait(2))
            latch_thread.start()
            time.sleep(0.05)
            self.assertTrue(latch_thread.is_alive(), "new latch must wait behind in-flight explicit clear")
            release.set()
            clear_thread.join(3)
            latch_thread.join(3)
        finally:
            release.set()
            self.ledger.clear_quarantine_fence_after_audit = original_clear
        self.assertFalse(clear_thread.is_alive())
        self.assertFalse(latch_thread.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(self.ledger.quarantine_fence_active())
        self.assertEqual(supervisor.state, GuardianRuntimeState.FENCED)
        self.assertTrue(supervisor._quarantine_fence_durable)

    def test_legacy_unbound_audit_survives_additive_migration_but_cannot_clear(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.latch_quarantine_failure("legacy migration fixture")
        supervisor.record_quarantine_recovery_audit("audit-record-legacy-0001", "d" * 64)
        with closing(self.ledger._connect()) as db:
            db.execute("DROP TRIGGER IF EXISTS guardian_quarantine_audit_must_bind_latch")
            db.execute("DROP TRIGGER IF EXISTS guardian_quarantine_clear_event_requires_latest_latch")
            db.execute("DROP TRIGGER IF EXISTS guardian_quarantine_fence_clear_requires_audit")
            db.execute("ALTER TABLE guardian_quarantine_recovery_audits DROP COLUMN latch_event_id")
        migrated = GuardianLedger(
            self.path, max_active_requests=4, trusted_os_adapter_keys={ADAPTER: KEY}
        )
        with closing(migrated._connect()) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(guardian_quarantine_recovery_audits)")}
            self.assertIn("latch_event_id", columns)
            row = db.execute("SELECT latch_event_id FROM guardian_quarantine_recovery_audits WHERE audit_record_id=?", ("audit-record-legacy-0001",)).fetchone()
            self.assertEqual(row[0], None)
        migrated_supervisor = GuardianRecoverySupervisor(migrated, FakeOSAdapter(migrated))
        with self.assertRaisesRegex(Exception, "latest quarantine latch"):
            migrated_supervisor.clear_quarantine_fence_after_audit("audit-record-legacy-0001")
        self.assertTrue(migrated.quarantine_fence_active())

    def test_duplicate_audit_id_cannot_be_rebound_to_a_new_latch(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.latch_quarantine_failure("first latch for duplicate audit test")
        supervisor.record_quarantine_recovery_audit("audit-record-duplicate-0001", "e" * 64)
        supervisor.latch_quarantine_failure("second latch invalidates first audit")
        with self.assertRaises(sqlite3.IntegrityError):
            supervisor.record_quarantine_recovery_audit("audit-record-duplicate-0001", "f" * 64)
        with self.assertRaisesRegex(Exception, "latest quarantine latch"):
            supervisor.clear_quarantine_fence_after_audit("audit-record-duplicate-0001")
        self.assertTrue(self.ledger.quarantine_fence_active())

    def test_separate_supervisor_instance_latch_invalidates_stale_audit(self):
        first = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        second = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        first.latch_quarantine_failure("first instance latch")
        first.record_quarantine_recovery_audit("audit-record-instance-0001", "1" * 64)
        second.latch_quarantine_failure("second instance new latch")
        with self.assertRaisesRegex(Exception, "latest quarantine latch"):
            first.clear_quarantine_fence_after_audit("audit-record-instance-0001")
        self.assertTrue(self.ledger.quarantine_fence_active())
        self.assertEqual(first.state, GuardianRuntimeState.FENCED)
        self.assertEqual(second.state, GuardianRuntimeState.FENCED)
    def test_ledger_rejects_unbound_recovery_audit_insert(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.latch_quarantine_failure("direct audit trigger test")
        with closing(self.ledger._connect()) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "must bind an existing LATCH"):
                db.execute("INSERT INTO guardian_quarantine_recovery_audits(audit_record_id,evidence_sha256,created_at,latch_event_id) VALUES(?,?,?,NULL)", ("audit-record-unbound-0001", "a" * 64, self.ledger._now()))
        self.assertTrue(self.ledger.quarantine_fence_active())

    def test_ledger_rejects_stale_clear_event_and_direct_meta_clear(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        supervisor.latch_quarantine_failure("first latch before valid clear")
        supervisor.record_quarantine_recovery_audit("audit-record-valid-clear-01", "b" * 64)
        supervisor.clear_quarantine_fence_after_audit("audit-record-valid-clear-01")
        supervisor.latch_quarantine_failure("newer latch after prior clear")
        with closing(self.ledger._connect()) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "latest LATCH"):
                db.execute("INSERT INTO guardian_quarantine_fence_events(action,reason,audit_record_id,created_at) VALUES('CLEAR_AFTER_AUDIT','stale direct clear','audit-record-valid-clear-01',?)", (self.ledger._now(),))
            with self.assertRaisesRegex(sqlite3.IntegrityError, "bound to the latest LATCH"):
                db.execute("UPDATE guardian_meta SET value='0' WHERE key='quarantine_fenced'")
        self.assertTrue(self.ledger.quarantine_fence_active())
        self.assertEqual(supervisor.state, GuardianRuntimeState.FENCED)

    def test_new_process_latch_invalidates_parent_process_audit(self):
        parent = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        parent.latch_quarantine_failure("parent process initial latch")
        parent.record_quarantine_recovery_audit("audit-record-process-0001", "2" * 64)
        child_code = r'''
import sys
from xg_platform.guardian_ledger import GuardianLedger
from xg_platform.guardian_runtime import GuardianRecoverySupervisor
ledger = GuardianLedger(sys.argv[1], max_active_requests=4, trusted_os_adapter_keys={"test-guardian-adapter": b"G" * 48})
supervisor = GuardianRecoverySupervisor(ledger, object())
supervisor.latch_quarantine_failure("child process appended newer latch")
print("CHILD_LATCH=OK")
'''
        result = subprocess.run(
            [sys.executable, "-c", child_code, str(self.path)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, msg=result.stdout + result.stderr)
        self.assertIn("CHILD_LATCH=OK", result.stdout)
        with self.assertRaisesRegex(Exception, "latest quarantine latch"):
            parent.clear_quarantine_fence_after_audit("audit-record-process-0001")
        self.assertTrue(self.ledger.quarantine_fence_active())
        self.assertEqual(parent.state, GuardianRuntimeState.FENCED)
    def test_empty_ledger_starts_ready_and_releases_recovery_gate(self):
        adapter = FakeOSAdapter(self.ledger)
        supervisor = GuardianRecoverySupervisor(self.ledger, adapter)
        report = supervisor.start()
        self.assertTrue(report.accepting_requests)
        self.assertEqual(report.remaining, 0)
        self.assertEqual(adapter.calls, 0)
        with closing(self.ledger._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0], "0")

    def test_start_reconciles_every_open_request_before_ready(self):
        self.prepare_open_request()
        adapter = FakeOSAdapter(self.ledger)
        supervisor = GuardianRecoverySupervisor(self.ledger, adapter)
        report = supervisor.start()
        self.assertEqual(report.attempted, 1)
        self.assertEqual(report.closed, 1)
        self.assertEqual(report.remaining, 0)
        self.assertTrue(report.accepting_requests)
        self.assertEqual(self.ledger.get(REQ).state.value, "CLOSED")

    def test_failed_os_reconciliation_keeps_recovery_only_and_retries_without_new_generation(self):
        self.prepare_open_request()
        adapter = FakeOSAdapter(self.ledger, fail_count=1)
        supervisor = GuardianRecoverySupervisor(self.ledger, adapter)
        first = supervisor.start()
        generation = self.ledger.current_recovery_generation()
        self.assertFalse(first.accepting_requests)
        self.assertEqual(first.remaining, 1)
        second = supervisor.retry_reconciliation()
        self.assertTrue(second.accepting_requests)
        self.assertEqual(self.ledger.current_recovery_generation(), generation)
        self.assertEqual(adapter.calls, 2)

    def test_invalid_os_evidence_keeps_capacity_reserved(self):
        self.prepare_open_request()
        adapter = FakeOSAdapter(self.ledger, invalid=True)
        supervisor = GuardianRecoverySupervisor(self.ledger, adapter)
        report = supervisor.start()
        self.assertFalse(report.accepting_requests)
        self.assertEqual(report.remaining, 1)
        self.assertEqual(self.ledger.active_count(), 1)

    def test_incomplete_evidence_bundle_is_rejected(self):
        self.prepare_open_request()
        class Incomplete(FakeOSAdapter):
            def reconcile_closed_resources(self, request):
                return {}
        supervisor = GuardianRecoverySupervisor(self.ledger, Incomplete(self.ledger))
        report = supervisor.start()
        self.assertFalse(report.accepting_requests)
        self.assertEqual(report.failures, 1)
        self.assertEqual(self.ledger.active_count(), 1)

    def test_start_is_idempotent_after_ready_and_does_not_advance_generation(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger))
        self.assertTrue(supervisor.start().accepting_requests)
        generation = self.ledger.current_recovery_generation()
        self.assertTrue(supervisor.start().accepting_requests)
        self.assertEqual(self.ledger.current_recovery_generation(), generation)

    def test_stop_accepting_prevents_reconciliation_retry(self):
        supervisor = GuardianRecoverySupervisor(self.ledger, FakeOSAdapter(self.ledger, fail_count=1))
        supervisor.start()
        supervisor.stop_accepting()
        self.assertEqual(supervisor.state, GuardianRuntimeState.STOPPING)
        with self.assertRaises(GuardianRuntimeError):
            supervisor.retry_reconciliation()

    def test_stop_during_blocked_reconciliation_cannot_be_overwritten_by_ready(self):
        self.prepare_open_request()
        entered = threading.Event()
        release = threading.Event()
        class BlockingAdapter(FakeOSAdapter):
            def reconcile_closed_resources(inner_self, request):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release blocking adapter")
                return super(BlockingAdapter, inner_self).reconcile_closed_resources(request)
        adapter = BlockingAdapter(self.ledger)
        supervisor = GuardianRecoverySupervisor(self.ledger, adapter)
        reports = []
        errors = []
        def run_start():
            try:
                reports.append(supervisor.start())
            except Exception as exc:
                errors.append(exc)
        worker = threading.Thread(target=run_start, daemon=True)
        worker.start()
        self.assertTrue(entered.wait(5), "adapter was not entered")
        supervisor.stop_accepting()
        self.assertEqual(supervisor.state, GuardianRuntimeState.STOPPING)
        release.set()
        worker.join(5)
        self.assertFalse(worker.is_alive(), "reconciliation thread did not finish")
        self.assertEqual(errors, [])
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0].state, GuardianRuntimeState.STOPPING)
        self.assertEqual(supervisor.state, GuardianRuntimeState.STOPPING)
        self.assertFalse(supervisor.accepting_requests)

    def test_concurrent_retries_are_serialized(self):
        self.prepare_open_request()
        entered = threading.Event()
        release = threading.Event()
        class CountingBlockingAdapter(FakeOSAdapter):
            def __init__(inner_self, ledger):
                super().__init__(ledger)
                inner_self.active = 0
                inner_self.max_active = 0
                inner_self.guard = threading.Lock()
            def reconcile_closed_resources(inner_self, request):
                with inner_self.guard:
                    inner_self.active += 1
                    inner_self.max_active = max(inner_self.max_active, inner_self.active)
                    inner_self.calls += 1
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release blocking adapter")
                generation = inner_self.ledger.current_recovery_generation()
                result = {kind: OSAdapterEvidence.sign(
                    adapter_id=ADAPTER, request_id=request.request_id,
                    recovery_generation=generation, kind=kind, observed_value="CLOSED", key=KEY,
                ) for kind in RESOURCES}
                with inner_self.guard:
                    inner_self.active -= 1
                return result
        adapter = CountingBlockingAdapter(self.ledger)
        supervisor = GuardianRecoverySupervisor(self.ledger, adapter)
        first_errors = []
        second_errors = []
        first = threading.Thread(target=lambda: _capture(supervisor.start, first_errors), daemon=True)
        first.start()
        self.assertTrue(entered.wait(5), "first adapter call did not start")
        second = threading.Thread(target=lambda: _capture(supervisor.retry_reconciliation, second_errors), daemon=True)
        second.start()
        time.sleep(0.05)
        self.assertEqual(adapter.max_active, 1)
        release.set()
        first.join(5); second.join(5)
        self.assertFalse(first.is_alive(), "first reconciliation did not finish")
        self.assertFalse(second.is_alive(), "second reconciliation did not finish")
        self.assertEqual(adapter.max_active, 1)
        self.assertEqual(adapter.calls, 1)
        self.assertEqual(first_errors, [])
        self.assertEqual(len(second_errors), 1)
        self.assertIsInstance(second_errors[0], GuardianRuntimeError)
        self.assertEqual(supervisor.state, GuardianRuntimeState.READY)


def _capture(callback, errors):
    try:
        callback()
    except Exception as exc:
        errors.append(exc)


if __name__ == "__main__":
    unittest.main()
