import unittest
import tempfile
from pathlib import Path

from xg_platform.guardian_service_host import (
    GuardianServiceHost, GuardianServiceHostError, GuardianServiceHostState,
)
from xg_platform.guardian_runtime import GuardianRecoveryReport, GuardianRecoverySupervisor, GuardianRuntimeState
from xg_platform.guardian_ledger import GuardianLedger

EPOCH = "a" * 32
OWNER = "b" * 32


class FakeLease:
    def __init__(self, *, epoch=EPOCH, generation=7, owner=OWNER, fail_assert_at=None, fail_release=False):
        self.guardian_instance_id = epoch
        self.owner_generation = generation
        self.owner_instance_id = owner
        self.assert_calls = 0
        self.fail_assert_at = fail_assert_at
        self.fail_release = fail_release
        self.released = False

    def assert_current(self):
        self.assert_calls += 1
        if self.fail_assert_at == self.assert_calls:
            raise RuntimeError("injected stale owner")

    def release(self):
        if self.fail_release:
            raise RuntimeError("injected release failure")
        self.released = True


class FakeFence:
    def __init__(self, lease=None, error=None):
        self.lease = lease or FakeLease()
        self.error = error
        self.calls = 0

    def acquire(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.lease


class FakeSupervisor:
    def __init__(self, reports=None, error=None):
        self.reports = list(reports or [GuardianRecoveryReport(0, 0, 0, 0, GuardianRuntimeState.READY)])
        self.error = error
        self.start_calls = 0
        self.retry_calls = 0
        self.stop_calls = 0
        self.quarantine_fenced = False
        self.latch_calls = []
        self.clear_audit_ids = []

    def latch_quarantine_failure(self, reason):
        self.quarantine_fenced = True
        self.latch_calls.append(reason)

    def clear_quarantine_fence_after_audit(self, audit_record_id):
        if not self.quarantine_fenced or len(audit_record_id) < 16:
            raise RuntimeError("explicit audit required")
        self.clear_audit_ids.append(audit_record_id)
        self.quarantine_fenced = False

    def start(self):
        self.start_calls += 1
        if self.error:
            raise self.error
        return self.reports.pop(0)

    def retry_reconciliation(self):
        self.retry_calls += 1
        if self.error:
            raise self.error
        return self.reports.pop(0)

    def stop_accepting(self):
        self.stop_calls += 1


class FakeReadinessGate:
    def __init__(self, *, ready=True):
        self.ready = ready
        self.start_calls = 0
        self.stop_calls = 0
        self.fence_calls = 0
        self.state = "STOPPED"

    def start(self, lease):
        self.start_calls += 1
        self.state = "READY" if self.ready else "RECOVERY_ONLY"
        return self.ready

    def retry(self, lease):
        return self.ready

    def stop_accepting(self):
        self.stop_calls += 1
        if self.state != "FENCED":
            self.state = "RECOVERY_ONLY"

    def owner_fence_lost(self):
        self.fence_calls += 1
        self.state = "FENCED"


class FakeListener:
    def __init__(self, *, start_error=None, start_after_side_effect_error=None, stop_error=None):
        self.start_error = start_error
        self.start_after_side_effect_error = start_after_side_effect_error
        self.stop_error = stop_error
        self.started_epochs = []
        self.stop_calls = 0
        self.active = False

    def start(self, guardian_instance_id, owner_generation):
        if self.start_error:
            raise self.start_error
        self.started_epochs.append((guardian_instance_id, owner_generation))
        self.active = True
        if self.start_after_side_effect_error:
            raise self.start_after_side_effect_error

    def stop(self):
        self.stop_calls += 1
        if self.stop_error:
            raise self.stop_error
        self.active = False


class GuardianServiceHostTests(unittest.TestCase):
    def build(self, *, lease=None, reports=None, fence_error=None, supervisor_error=None,
              listener_start_error=None, listener_start_after_side_effect_error=None,
              listener_stop_error=None, readiness_gate=None):
        fence = FakeFence(lease=lease, error=fence_error)
        supervisor = FakeSupervisor(reports=reports, error=supervisor_error)
        listener = FakeListener(start_error=listener_start_error,
                                start_after_side_effect_error=listener_start_after_side_effect_error,
                                stop_error=listener_stop_error)
        host = GuardianServiceHost(owner_fence=fence, supervisor=supervisor, listener=listener,
                                   readiness_gate=readiness_gate)
        return host, fence, supervisor, listener

    def test_listener_starts_only_after_owner_and_recovery_ready(self):
        host, fence, supervisor, listener = self.build()
        report = host.start()
        self.assertTrue(report.accepting_requests)
        self.assertEqual(fence.calls, 1)
        self.assertEqual(supervisor.start_calls, 1)
        self.assertEqual(listener.started_epochs, [(EPOCH, 7)])
        self.assertEqual(host.state, GuardianServiceHostState.READY)

    def test_not_persisted_quarantine_maps_to_sticky_fenced_and_blocks_auto_takeover(self):
        class NotPersisted(RuntimeError):
            quarantine_persistence_failed = True
        host, fence, supervisor, listener = self.build(fence_error=NotPersisted("NOT_PERSISTED:OSError"))
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(host.state, GuardianServiceHostState.FENCED)
        self.assertFalse(host.accepting_requests)
        self.assertEqual(len(supervisor.latch_calls), 1)
        self.assertEqual(listener.started_epochs, [])
        with self.assertRaisesRegex(GuardianServiceHostError, "explicit recovery and audit"):
            host.start()
        self.assertEqual(fence.calls, 1)
        with self.assertRaisesRegex(GuardianServiceHostError, "explicit recovery and audit"):
            host.stop()
        report = host.clear_quarantine_fence_after_audit(audit_record_id="audit-record-20261219-001")
        self.assertEqual(report.state, GuardianServiceHostState.STOPPED)
        self.assertEqual(supervisor.clear_audit_ids, ["audit-record-20261219-001"])

    def test_real_supervisor_latch_survives_service_host_reconstruction(self):
        class NotPersisted(RuntimeError):
            quarantine_persistence_failed = True
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "guardian.sqlite3"
            ledger = GuardianLedger(db)
            supervisor = GuardianRecoverySupervisor(ledger, object())
            fence = FakeFence(error=NotPersisted("quarantine_persistence=NOT_PERSISTED:OSError"))
            listener = FakeListener()
            host = GuardianServiceHost(owner_fence=fence, supervisor=supervisor, listener=listener)
            with self.assertRaises(GuardianServiceHostError):
                host.start()
            self.assertEqual(host.state, GuardianServiceHostState.FENCED)
            self.assertTrue(ledger.quarantine_fence_active())

            # New process objects over the same durable Guardian ledger still see FENCED.
            ledger2 = GuardianLedger(db)
            supervisor2 = GuardianRecoverySupervisor(ledger2, object())
            fence2 = FakeFence()
            host2 = GuardianServiceHost(owner_fence=fence2, supervisor=supervisor2, listener=FakeListener())
            with self.assertRaisesRegex(GuardianServiceHostError, "persistently FENCED"):
                host2.start()
            self.assertEqual(fence2.calls, 0)
            self.assertFalse(host2.accepting_requests)

            audit_id = "audit-record-20261219-002"
            supervisor2.record_quarantine_recovery_audit(audit_id, "a"*64)
            recovered = host2.clear_quarantine_fence_after_audit(audit_record_id=audit_id)
            self.assertEqual(recovered.state, GuardianServiceHostState.STOPPED)
            self.assertFalse(ledger2.quarantine_fence_active())

    def test_resource_start_failure_revokes_already_ready_dispatch_gate(self):
        gate = FakeReadinessGate()
        host, _, _, listener = self.build(supervisor_error=RuntimeError("resource recovery failed"),
                                          readiness_gate=gate)
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertEqual(gate.state, "RECOVERY_ONLY")
        self.assertEqual(gate.stop_calls, 1)
        self.assertEqual(gate.fence_calls, 0)
        self.assertEqual(listener.started_epochs, [])

    def test_persistent_quarantine_revokes_dispatch_gate_as_fenced(self):
        class NotPersisted(RuntimeError):
            quarantine_persistence_failed = True
        gate = FakeReadinessGate()
        host, _, _, listener = self.build(supervisor_error=NotPersisted("quarantine write failed"),
                                          readiness_gate=gate)
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(host.state, GuardianServiceHostState.FENCED)
        self.assertEqual(gate.state, "FENCED")
        self.assertEqual(gate.fence_calls, 1)
        self.assertEqual(listener.started_epochs, [])

    def test_owner_fence_failure_never_starts_supervisor_or_listener(self):
        host, _, supervisor, listener = self.build(fence_error=RuntimeError("busy"))
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertEqual(supervisor.start_calls, 0)
        self.assertEqual(listener.started_epochs, [])

    def test_invalid_epoch_is_rejected_before_recovery_or_listener(self):
        lease = FakeLease(epoch="not-an-epoch")
        host, _, supervisor, listener = self.build(lease=lease)
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(supervisor.start_calls, 0)
        self.assertEqual(listener.started_epochs, [])

    def test_recovery_only_does_not_start_listener_and_can_retry(self):
        pending = GuardianRecoveryReport(1, 0, 1, 1, GuardianRuntimeState.RECOVERY_ONLY)
        ready = GuardianRecoveryReport(1, 1, 0, 0, GuardianRuntimeState.READY)
        host, _, supervisor, listener = self.build(reports=[pending, ready])
        first = host.start()
        self.assertEqual(first.state, GuardianServiceHostState.RECOVERY_ONLY)
        self.assertFalse(first.accepting_requests)
        self.assertEqual(listener.started_epochs, [])
        second = host.retry_recovery()
        self.assertTrue(second.accepting_requests)
        self.assertEqual(supervisor.retry_calls, 1)
        self.assertEqual(listener.started_epochs, [(EPOCH, 7)])

    def test_ready_resource_supervisor_is_not_retried_when_additional_gate_blocks_listener(self):
        class ReadySupervisor(FakeSupervisor):
            state = GuardianRuntimeState.READY
            def start(self):
                self.start_calls += 1
                return GuardianRecoveryReport(0,0,0,0,GuardianRuntimeState.READY)
            def retry_reconciliation(self):
                raise AssertionError("READY resource supervisor must not be retried")
        class BlockingGate:
            def start(self,lease): return False
            def retry(self,lease): return False
            def stop_accepting(self): pass
            def owner_fence_lost(self): pass
        fence=FakeFence();supervisor=ReadySupervisor();listener=FakeListener()
        host=GuardianServiceHost(owner_fence=fence,supervisor=supervisor,
                                 listener=listener,readiness_gate=BlockingGate())
        first=host.start()
        self.assertEqual(first.state,GuardianServiceHostState.RECOVERY_ONLY)
        second=host.retry_recovery()
        self.assertEqual(second.state,GuardianServiceHostState.RECOVERY_ONLY)
        self.assertEqual(supervisor.start_calls,1)
        self.assertEqual(listener.started_epochs,[])
        host.stop()

    def test_retry_requires_owner_held_recovery_only(self):
        host, _, _, _ = self.build()
        with self.assertRaises(GuardianServiceHostError):
            host.retry_recovery()

    def test_owner_fence_is_rechecked_before_and_after_listener_start(self):
        lease = FakeLease(fail_assert_at=3)
        host, _, _, listener = self.build(lease=lease)
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(host.state, GuardianServiceHostState.FENCED)
        self.assertEqual(listener.started_epochs, [(EPOCH, 7)])
        self.assertEqual(listener.stop_calls, 1)

    def test_listener_stop_failure_after_startup_fence_loss_retains_lease_and_fences_gate(self):
        lease = FakeLease(fail_assert_at=3)
        gate = FakeReadinessGate()
        host, _, _, listener = self.build(
            lease=lease, listener_stop_error=RuntimeError("listener still accepting"),
            readiness_gate=gate)
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        report = host.report()
        self.assertEqual(report.state, GuardianServiceHostState.FENCED)
        self.assertTrue(report.listener_started)
        self.assertEqual(listener.started_epochs, [(EPOCH, 7)])
        self.assertEqual(listener.stop_calls, 1)
        self.assertFalse(lease.released)
        self.assertEqual(gate.state, "FENCED")
        self.assertEqual(gate.fence_calls, 1)

    def test_listener_start_failure_retains_owner_lease_and_fails_closed(self):
        lease = FakeLease()
        host, _, _, listener = self.build(lease=lease, listener_start_error=RuntimeError("bind failed"))
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertFalse(lease.released)
        self.assertEqual(listener.started_epochs, [])
        self.assertEqual(listener.stop_calls, 1)
        self.assertFalse(listener.active)

    def test_listener_start_side_effect_then_error_is_compensated(self):
        lease = FakeLease()
        host, _, _, listener = self.build(
            lease=lease,
            listener_start_after_side_effect_error=RuntimeError("bind completed then failed"),
        )
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        report = host.report()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertFalse(report.listener_started)
        self.assertEqual(listener.stop_calls, 1)
        self.assertFalse(listener.active)
        self.assertFalse(lease.released)

    def test_listener_start_and_compensating_stop_failure_keeps_unknown_fenced(self):
        lease = FakeLease()
        host, _, _, listener = self.build(
            lease=lease,
            listener_start_after_side_effect_error=RuntimeError("listener started then failed"),
            listener_stop_error=RuntimeError("listener stop not confirmed"),
        )
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        report = host.report()
        self.assertEqual(report.state, GuardianServiceHostState.FENCED)
        self.assertTrue(report.listener_started)
        self.assertTrue(listener.active)
        self.assertEqual(listener.stop_calls, 1)
        self.assertFalse(lease.released)

    def test_fence_loss_stops_acceptance_and_never_releases_stale_lease(self):
        lease = FakeLease()
        host, _, supervisor, listener = self.build(lease=lease)
        host.start()
        report = host.owner_fence_lost()
        self.assertEqual(report.state, GuardianServiceHostState.FENCED)
        self.assertFalse(report.accepting_requests)
        self.assertEqual(listener.stop_calls, 1)
        self.assertEqual(supervisor.stop_calls, 1)
        self.assertFalse(lease.released)

    def test_unconfirmed_listener_stop_retains_lease(self):
        lease = FakeLease()
        host, _, _, _ = self.build(lease=lease, listener_stop_error=RuntimeError("still accepting"))
        host.start()
        report = host.owner_fence_lost()
        self.assertEqual(report.state, GuardianServiceHostState.FENCED)
        self.assertTrue(report.listener_started)
        self.assertFalse(lease.released)

    def test_normal_stop_stops_listener_before_releasing_owner_lease(self):
        lease = FakeLease()
        host, _, _, listener = self.build(lease=lease)
        host.start()
        report = host.stop()
        self.assertEqual(report.state, GuardianServiceHostState.STOPPED)
        self.assertFalse(report.listener_started)
        self.assertTrue(lease.released)
        self.assertEqual(listener.stop_calls, 1)

    def test_unconfirmed_listener_stop_prevents_owner_release(self):
        lease = FakeLease()
        host, _, _, _ = self.build(lease=lease, listener_stop_error=RuntimeError("stop failed"))
        host.start()
        with self.assertRaises(GuardianServiceHostError):
            host.stop()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertFalse(lease.released)

    def test_unconfirmed_owner_release_keeps_lease_reference(self):
        lease = FakeLease(fail_release=True)
        host, _, _, _ = self.build(lease=lease)
        host.start()
        with self.assertRaises(GuardianServiceHostError):
            host.stop()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertEqual(host.report().guardian_instance_id, EPOCH)
        self.assertEqual(host.report().owner_generation, 7)

    def test_idempotent_start_does_not_acquire_second_owner(self):
        host, fence, _, _ = self.build()
        host.start()
        host.start()
        self.assertEqual(fence.calls, 1)

    def test_stop_from_recovery_only_releases_lease_without_listener(self):
        pending = GuardianRecoveryReport(1, 0, 1, 1, GuardianRuntimeState.RECOVERY_ONLY)
        lease = FakeLease()
        host, _, _, listener = self.build(lease=lease, reports=[pending])
        host.start()
        host.stop()
        self.assertTrue(lease.released)
        self.assertEqual(listener.started_epochs, [])


if __name__ == "__main__":
    unittest.main()
