"""P0-F Guardian composition boundary contract tests.

Cross-component fault injection at the composition boundary
(CompositionRoot/Host/Dispatcher-gate/Listener-Protocol): ownership,
start/stop ordering, failure compensation and state observability.
Offline contract layer only; a real Listener/SCM/TPM remains NOT TESTED
(H2-D, requires separate approval).
"""
import itertools
import unittest

from xg_platform.guardian_runtime import GuardianRecoveryReport, GuardianRuntimeState
from xg_platform.guardian_service_host import (
    GuardianListenerState, GuardianServiceHost, GuardianServiceHostError,
    GuardianServiceHostState,
)

EPOCH = "a" * 32
OWNER = "b" * 32


class FakeLease:
    guardian_instance_id = EPOCH
    owner_generation = 7
    owner_instance_id = OWNER

    def __init__(self, *, assert_error=None, release_error=None):
        self.assert_error = assert_error
        self.release_error = release_error
        self.released = False
        self.assert_calls = 0

    def assert_current(self):
        self.assert_calls += 1
        if self.assert_error:
            raise self.assert_error

    def release(self):
        if self.release_error:
            raise self.release_error
        self.released = True


class FakeFence:
    def __init__(self, lease, acquire_error=None):
        self.lease = lease
        self.acquire_error = acquire_error

    def acquire(self):
        if self.acquire_error:
            raise self.acquire_error
        return self.lease


class FakeSupervisor:
    def __init__(self, events, *, ready=True, start_error=None,
                 retry_error=None, stop_error=None):
        self.events = events
        self.ready = ready
        self.start_error = start_error
        self.retry_error = retry_error
        self.stop_error = stop_error
        self.quarantine_fenced = False
        self.cleared_audit_ids = []

    def _report(self):
        state = GuardianRuntimeState.READY if self.ready else GuardianRuntimeState.RECOVERY_ONLY
        return GuardianRecoveryReport(0, 0, 0, 0, state)

    def start(self):
        self.events.append("supervisor_start")
        if self.start_error:
            raise self.start_error
        return self._report()

    def retry_reconciliation(self):
        self.events.append("supervisor_retry")
        if self.retry_error:
            raise self.retry_error
        return self._report()

    def stop_accepting(self):
        self.events.append("supervisor_stop")
        if self.stop_error:
            raise self.stop_error

    def latch_quarantine_failure(self, reason):
        self.quarantine_fenced = True

    def clear_quarantine_fence_after_audit(self, audit_record_id):
        self.cleared_audit_ids.append(audit_record_id)
        self.quarantine_fenced = False


class FakeGate:
    def __init__(self, events, *, ready=True, start_error=None,
                 retry_error=None, stop_error=None, fence_error=None):
        self.events = events
        self.ready = ready
        self.start_error = start_error
        self.retry_error = retry_error
        self.stop_error = stop_error
        self.fence_error = fence_error

    def start(self, lease):
        self.events.append("gate_start")
        if self.start_error:
            raise self.start_error
        return self.ready

    def retry(self, lease):
        self.events.append("gate_retry")
        if self.retry_error:
            raise self.retry_error
        return self.ready

    def stop_accepting(self):
        self.events.append("gate_stop")
        if self.stop_error:
            raise self.stop_error

    def owner_fence_lost(self):
        self.events.append("gate_fence_lost")
        if self.fence_error:
            raise self.fence_error


class FakeListener:
    def __init__(self, events, *, start_error=None, stop_error=None,
                 accept_after_start=True):
        self.events = events
        self.start_error = start_error
        self.stop_error = stop_error
        self.accept_after_start = accept_after_start
        self._state = GuardianListenerState.STOPPED
        self.in_flight = 0

    @property
    def state(self):
        return self._state

    @property
    def accepting(self):
        return self._state is GuardianListenerState.ACCEPTING

    @property
    def in_flight_connections(self):
        return self.in_flight

    def start(self, guardian_instance_id, owner_generation):
        self.events.append("listener_start")
        if self.start_error:
            raise self.start_error
        self._state = (GuardianListenerState.ACCEPTING if self.accept_after_start
                       else GuardianListenerState.STARTING)

    def stop(self, timeout_seconds=5.0):
        self.events.append("listener_stop")
        if self.stop_error:
            self._state = GuardianListenerState.FAILED
            raise self.stop_error
        self._state = GuardianListenerState.STOPPED


def build(*, lease=None, fence_error=None, supervisor=None, gate=None,
          listener=None):
    events = []
    lease = lease or FakeLease()
    supervisor = supervisor or FakeSupervisor(events)
    gate = gate or FakeGate(events)
    listener = listener or FakeListener(events)
    for component in (supervisor, gate, listener):
        component.events = events
    host = GuardianServiceHost(
        owner_fence=FakeFence(lease, acquire_error=fence_error),
        supervisor=supervisor, listener=listener, readiness_gate=gate)
    return host, lease, supervisor, gate, listener, events


class ListenerProtocolBoundaryTests(unittest.TestCase):
    def test_listener_without_observability_surface_cannot_be_composed(self):
        class Minimal:
            def start(self, instance, generation):
                pass

            def stop(self, timeout_seconds=5.0):
                pass

        events = []
        with self.assertRaises(TypeError):
            GuardianServiceHost(
                owner_fence=FakeFence(FakeLease()),
                supervisor=FakeSupervisor(events), listener=Minimal(),
                readiness_gate=FakeGate(events))

    def test_listener_with_invalid_surface_types_cannot_be_composed(self):
        for state, accepting, in_flight in (
                ("ACCEPTING", True, 0),          # state not the enum
                (GuardianListenerState.STOPPED, "yes", 0),
                (GuardianListenerState.STOPPED, False, -1),
                (GuardianListenerState.STOPPED, False, True)):  # bool is not int here
            class BadSurface(FakeListener):
                @property
                def accepting(self):
                    return self._accepting_override

            listener = BadSurface([])
            listener._accepting_override = accepting
            listener._state = state
            listener.in_flight = in_flight
            with self.assertRaises(TypeError, msg=(state, accepting, in_flight)):
                build(listener=listener)

    def test_report_surfaces_listener_accept_surface(self):
        host, lease, supervisor, gate, listener, events = build()
        report = host.start()
        self.assertEqual(report.listener_state, GuardianListenerState.ACCEPTING)
        self.assertTrue(report.listener_accepting)
        self.assertEqual(report.listener_in_flight_connections, 0)
        self.assertTrue(report.accepting_requests)
        listener.in_flight = 3
        self.assertEqual(host.report().listener_in_flight_connections, 3)

    def test_silently_dead_listener_makes_accepting_requests_false(self):
        host, lease, supervisor, gate, listener, events = build()
        host.start()
        listener._state = GuardianListenerState.FAILED
        report = host.report()
        self.assertEqual(report.state, GuardianServiceHostState.READY)
        self.assertEqual(report.listener_state, GuardianListenerState.FAILED)
        self.assertFalse(report.listener_accepting)
        self.assertFalse(report.accepting_requests)
        self.assertFalse(host.accepting_requests)

    def test_unobservable_listener_surface_reads_fail_closed(self):
        host, lease, supervisor, gate, listener, events = build()
        host.start()

        class BoomSurface(FakeListener):
            @property
            def accepting(self):
                raise RuntimeError("surface unavailable")

        host._listener = BoomSurface([])
        report = host.report()
        self.assertIsNone(report.listener_accepting)
        self.assertFalse(report.accepting_requests)

    def test_listener_start_without_accepting_is_compensated_and_fails_closed(self):
        events = []
        listener = FakeListener(events, accept_after_start=False)
        host, lease, supervisor, gate, listener, events = build(listener=listener)
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertIn("listener_stop", events)  # compensating stop ran
        self.assertFalse(host.report().listener_started)
        self.assertFalse(lease.released)  # lease retained on failed start
        self.assertIn("gate_stop", events)  # gate readiness revoked


class FenceAfterCleanStopTests(unittest.TestCase):
    def test_owner_fence_lost_after_clean_stop_is_noop(self):
        host, lease, supervisor, gate, listener, events = build()
        host.start()
        host.stop()
        self.assertTrue(lease.released)
        events.clear()
        report = host.owner_fence_lost()
        self.assertEqual(report.state, GuardianServiceHostState.STOPPED)
        self.assertEqual(events, [])  # nothing re-stopped, no resurrection

    def test_owner_fence_lost_before_start_is_noop(self):
        host, lease, supervisor, gate, listener, events = build()
        report = host.owner_fence_lost()
        self.assertEqual(report.state, GuardianServiceHostState.STOPPED)
        self.assertEqual(events, [])


class FencedLeaseReconciliationTests(unittest.TestCase):
    def test_fenced_lease_reconcile_then_audit_clear_reaches_stopped(self):
        host, lease, supervisor, gate, listener, events = build()
        host.start()
        host.owner_fence_lost()
        self.assertTrue(host.report().fence_fully_confirmed)
        # Previously unreachable: stop refuses FENCED and audit-clear
        # required the lease to already be reconciled.
        with self.assertRaises(GuardianServiceHostError):
            host.clear_quarantine_fence_after_audit(audit_record_id="audit-1")
        report = host.reconcile_fenced_lease_after_audit(audit_record_id="audit-1")
        self.assertFalse(lease.released)  # stale lease is never released
        self.assertEqual(report.lease_reconciled_audit_record_id, "audit-1")
        report = host.clear_quarantine_fence_after_audit(audit_record_id="audit-1")
        self.assertEqual(report.state, GuardianServiceHostState.STOPPED)
        self.assertEqual(supervisor.cleared_audit_ids, ["audit-1"])

    def test_reconcile_requires_fenced_state_audit_id_and_confirmed_steps(self):
        host, lease, supervisor, gate, listener, events = build()
        with self.assertRaises(GuardianServiceHostError):
            host.reconcile_fenced_lease_after_audit(audit_record_id="audit-1")
        host.start()
        host.owner_fence_lost()
        with self.assertRaises(GuardianServiceHostError):
            host.reconcile_fenced_lease_after_audit(audit_record_id="  ")
        host.reconcile_fenced_lease_after_audit(audit_record_id="audit-1")
        with self.assertRaises(GuardianServiceHostError):
            host.reconcile_fenced_lease_after_audit(audit_record_id="audit-2")

    def test_reconcile_blocked_while_listener_stop_unconfirmed_then_retry(self):
        events = []
        listener = FakeListener(events, stop_error=RuntimeError("stop stuck"))
        host, lease, supervisor, gate, listener, events = build(listener=listener)
        host.start()
        host.owner_fence_lost()
        self.assertFalse(host.report().fence_fully_confirmed)
        with self.assertRaises(GuardianServiceHostError):
            host.reconcile_fenced_lease_after_audit(audit_record_id="audit-1")
        listener.stop_error = None
        host.owner_fence_lost()  # retry entry point (G-05)
        self.assertTrue(host.report().fence_fully_confirmed)
        host.reconcile_fenced_lease_after_audit(audit_record_id="audit-1")
        self.assertFalse(lease.released)


class StartFailureMatrixTests(unittest.TestCase):
    """Every start-path component failure: fail closed, no listener
    acceptance, gate readiness revoked, lease retained (never released)."""

    def test_start_failure_matrix(self):
        cases = {
            "fence_acquire": dict(fence_error=RuntimeError("no fence")),
            "gate_start": dict(gate=FakeGate([], start_error=RuntimeError("gate"))),
            "supervisor_start": dict(
                supervisor=FakeSupervisor([], start_error=RuntimeError("sup"))),
            "listener_start": dict(
                listener=FakeListener([], start_error=RuntimeError("lis"))),
            "lease_assert": dict(lease=FakeLease(assert_error=RuntimeError("stale"))),
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                host, lease, supervisor, gate, listener, events = build(**kwargs)
                with self.assertRaises(GuardianServiceHostError):
                    host.start()
                self.assertIn(host.state, (GuardianServiceHostState.FAILED,
                                           GuardianServiceHostState.FENCED))
                self.assertFalse(host.report().accepting_requests)
                self.assertFalse(lease.released)
                if name != "fence_acquire":
                    # Gate readiness is always revoked on startup failure.
                    self.assertTrue(
                        "gate_stop" in events or "gate_fence_lost" in events,
                        events)

    def test_recovery_only_start_points_at_retry_recovery(self):
        events = []
        supervisor = FakeSupervisor(events, ready=False)
        host, lease, supervisor, gate, listener, events = build(supervisor=supervisor)
        self.assertEqual(host.start().state, GuardianServiceHostState.RECOVERY_ONLY)
        self.assertNotIn("listener_start", events)
        with self.assertRaises(GuardianServiceHostError) as ctx:
            host.start()
        self.assertIn("retry_recovery", str(ctx.exception))
        supervisor.ready = True
        self.assertTrue(host.retry_recovery().accepting_requests)


class StopFailureMatrixTests(unittest.TestCase):
    """Every subset of stop-step failures: all steps attempted in order,
    lease released only when every step confirmed."""

    def test_stop_failure_matrix(self):
        steps = ("listener", "gate", "supervisor")
        for failing in itertools.chain.from_iterable(
                itertools.combinations(steps, r) for r in range(len(steps) + 1)):
            with self.subTest(failing=failing):
                events = []
                listener = FakeListener(
                    events,
                    stop_error=RuntimeError("lis") if "listener" in failing else None)
                gate = FakeGate(
                    events,
                    stop_error=RuntimeError("gate") if "gate" in failing else None)
                supervisor = FakeSupervisor(
                    events,
                    stop_error=RuntimeError("sup") if "supervisor" in failing else None)
                host, lease, supervisor, gate, listener, events = build(
                    supervisor=supervisor, gate=gate, listener=listener)
                host.start()
                events.clear()
                if failing:
                    with self.assertRaises(GuardianServiceHostError):
                        host.stop()
                    self.assertEqual(host.state, GuardianServiceHostState.FAILED)
                    self.assertFalse(lease.released)
                else:
                    self.assertEqual(host.stop().state,
                                     GuardianServiceHostState.STOPPED)
                    self.assertTrue(lease.released)
                # All steps attempted, physical accept surface first.
                self.assertEqual(events, ["listener_stop", "gate_stop",
                                          "supervisor_stop"])

    def test_stop_lease_release_failure_retains_lease_and_is_retryable(self):
        lease = FakeLease(release_error=RuntimeError("release unknown"))
        host, lease, supervisor, gate, listener, events = build(lease=lease)
        host.start()
        with self.assertRaises(GuardianServiceHostError):
            host.stop()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertFalse(lease.released)
        lease.release_error = None
        self.assertEqual(host.stop().state, GuardianServiceHostState.STOPPED)
        self.assertTrue(lease.released)


class FenceFailureMatrixTests(unittest.TestCase):
    """Every subset of fence-step failures: all steps attempted, outcome
    observable per step, stale lease never released, retry confirms."""

    def test_fence_failure_matrix(self):
        steps = ("listener", "gate", "supervisor")
        for failing in itertools.chain.from_iterable(
                itertools.combinations(steps, r) for r in range(len(steps) + 1)):
            with self.subTest(failing=failing):
                events = []
                listener = FakeListener(
                    events,
                    stop_error=RuntimeError("lis") if "listener" in failing else None)
                gate = FakeGate(
                    events,
                    fence_error=RuntimeError("gate") if "gate" in failing else None)
                supervisor = FakeSupervisor(
                    events,
                    stop_error=RuntimeError("sup") if "supervisor" in failing else None)
                host, lease, supervisor, gate, listener, events = build(
                    supervisor=supervisor, gate=gate, listener=listener)
                host.start()
                report = host.owner_fence_lost()
                self.assertEqual(report.state, GuardianServiceHostState.FENCED)
                self.assertFalse(lease.released)
                self.assertEqual(report.fence_listener_stop_confirmed,
                                 "listener" not in failing)
                self.assertEqual(report.fence_gate_confirmed,
                                 "gate" not in failing)
                self.assertEqual(report.fence_supervisor_confirmed,
                                 "supervisor" not in failing)
                self.assertEqual(report.fence_fully_confirmed, not failing)
                self.assertEqual(len(report.fence_errors), len(failing))
                # Retry after fixing every step confirms the fence.
                listener.stop_error = gate.fence_error = supervisor.stop_error = None
                report = host.owner_fence_lost()
                self.assertTrue(report.fence_fully_confirmed)
                self.assertEqual(report.fence_errors, ())
                self.assertFalse(lease.released)


if __name__ == "__main__":
    unittest.main()
