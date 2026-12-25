"""Negative tests for Guardian lifecycle fixes G-01..G-05 (review N-01..N-06)."""
import threading
import time
import unittest

from xg_platform.guardian_accepted_connection import (
    AcceptedConnectionState, GuardianOfflineAcceptedConnection,
)
from xg_platform.guardian_composition_root import (
    CompositionReadiness, GuardianCompositionError, GuardianCompositionRoot,
    _DispatchReadinessGate, _fence_before_future_completion,
)
from xg_platform.guardian_connection_orchestrator import GuardianConnectionError
from xg_platform.guardian_runtime import GuardianRecoveryReport, GuardianRuntimeState
from xg_platform.guardian_service_host import (
    GuardianListenerState, GuardianServiceHost, GuardianServiceHostError,
    GuardianServiceHostState,
)
from xg_platform.windows_named_pipe import NamedPipeError
from xg_platform.windows_pipe_handle_owner import PipeHandleOwner

EPOCH = "a" * 32
OWNER = "b" * 32


class FakeLease:
    guardian_instance_id = EPOCH
    owner_generation = 7
    owner_instance_id = OWNER

    def __init__(self):
        self.released = False

    def assert_current(self):
        pass

    def release(self):
        self.released = True


class FakeFence:
    def __init__(self, lease):
        self.lease = lease

    def acquire(self):
        return self.lease


class FakeSupervisor:
    quarantine_fenced = False

    def __init__(self, events, stop_error=None):
        self.events = events
        self.stop_error = stop_error

    def start(self):
        return GuardianRecoveryReport(0, 0, 0, 0, GuardianRuntimeState.READY)

    def retry_reconciliation(self):
        return self.start()

    def stop_accepting(self):
        self.events.append("supervisor_stop")
        if self.stop_error:
            raise self.stop_error

    def latch_quarantine_failure(self, reason):
        self.quarantine_fenced = True

    def clear_quarantine_fence_after_audit(self, audit_record_id):
        self.quarantine_fenced = False


class FakeGate:
    def __init__(self, events, stop_error=None, fence_error=None):
        self.events = events
        self.stop_error = stop_error
        self.fence_error = fence_error

    def start(self, lease):
        return True

    def retry(self, lease):
        return True

    def stop_accepting(self):
        self.events.append("gate_stop")
        if self.stop_error:
            raise self.stop_error

    def owner_fence_lost(self):
        self.events.append("gate_fence_lost")
        if self.fence_error:
            raise self.fence_error


class FakeListener:
    """Implements the G-01 contract: state/accepting/in_flight + bounded stop."""

    def __init__(self, events, *, stop_error=None, stop_block_seconds=0.0):
        self.events = events
        self.stop_error = stop_error
        self.stop_block_seconds = stop_block_seconds
        self._state = GuardianListenerState.STOPPED
        self.stop_timeouts = []

    @property
    def state(self):
        return self._state

    @property
    def accepting(self):
        return self._state is GuardianListenerState.ACCEPTING

    @property
    def in_flight_connections(self):
        return 0

    def start(self, guardian_instance_id, owner_generation):
        self.events.append("listener_start")
        self._state = GuardianListenerState.ACCEPTING

    def stop(self, timeout_seconds=5.0):
        self.events.append("listener_stop")
        self.stop_timeouts.append(timeout_seconds)
        self._state = GuardianListenerState.STOPPING
        if self.stop_block_seconds:
            time.sleep(self.stop_block_seconds)  # ignores its budget on purpose
        if self.stop_error:
            self._state = GuardianListenerState.FAILED
            raise self.stop_error
        self._state = GuardianListenerState.STOPPED


def build_host(*, gate_error=None, gate_fence_error=None, supervisor_error=None,
               listener=None, listener_stop_timeout_seconds=5.0):
    events = listener.events if listener is not None else []
    lease = FakeLease()
    listener = listener or FakeListener(events)
    host = GuardianServiceHost(
        owner_fence=FakeFence(lease),
        supervisor=FakeSupervisor(events, stop_error=supervisor_error),
        listener=listener,
        readiness_gate=FakeGate(events, stop_error=gate_error,
                                fence_error=gate_fence_error),
        listener_stop_timeout_seconds=listener_stop_timeout_seconds,
    )
    return host, lease, listener, events


class GuardianLifecycleFixTests(unittest.TestCase):
    # N-01 / G-01: a listener stop that ignores its budget must not block
    # Host.stop (or owner_fence_lost) unboundedly.
    def test_n01_blocking_listener_stop_times_out_and_state_is_observable(self):
        events = []
        listener = FakeListener(events, stop_block_seconds=2.0)
        host, lease, _, _ = build_host(listener=listener,
                                       listener_stop_timeout_seconds=0.2)
        host.start()
        started = time.monotonic()
        with self.assertRaisesRegex(GuardianServiceHostError, "timed out"):
            host.stop()
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertTrue(host.report().listener_started)  # unconfirmed, retained
        self.assertFalse(lease.released)
        self.assertEqual(listener.stop_timeouts, [0.2])  # budget passed through
        # owner_fence_lost is not blocked behind the hung stop either.
        started = time.monotonic()
        report = host.owner_fence_lost()
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(report.state, GuardianServiceHostState.FENCED)

    def test_n01_listener_contract_exposes_state_accepting_and_in_flight(self):
        host, _, listener, _ = build_host()
        self.assertEqual(listener.state, GuardianListenerState.STOPPED)
        self.assertFalse(listener.accepting)
        host.start()
        self.assertEqual(listener.state, GuardianListenerState.ACCEPTING)
        self.assertTrue(listener.accepting)
        self.assertEqual(listener.in_flight_connections, 0)
        host.stop()
        self.assertEqual(listener.state, GuardianListenerState.STOPPED)

    # N-03 / G-03: listener stops first; a failing gate/supervisor must not
    # leave the physical accept surface open, and errors are aggregated.
    def test_n03_stop_order_is_listener_then_gate_then_supervisor(self):
        host, lease, _, events = build_host()
        host.start()
        events.clear()
        host.stop()
        self.assertEqual(events, ["listener_stop", "gate_stop", "supervisor_stop"])
        self.assertTrue(lease.released)

    def test_n03_gate_stop_failure_still_stops_listener_and_aggregates(self):
        host, lease, listener, events = build_host(
            gate_error=RuntimeError("gate stuck"),
            supervisor_error=RuntimeError("supervisor stuck"))
        host.start()
        events.clear()
        with self.assertRaises(GuardianServiceHostError) as ctx:
            host.stop()
        self.assertEqual(events, ["listener_stop", "gate_stop", "supervisor_stop"])
        self.assertEqual(listener.state, GuardianListenerState.STOPPED)
        self.assertFalse(host.report().listener_started)
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertFalse(lease.released)  # retained until every step confirms
        message = str(ctx.exception)
        self.assertIn("readiness gate", message)
        self.assertIn("Supervisor", message)

    def test_n03_listener_stop_failure_still_stops_gate_and_supervisor(self):
        events = []
        listener = FakeListener(events, stop_error=RuntimeError("still accepting"))
        host, lease, _, _ = build_host(listener=listener)
        host.start()
        events.clear()
        with self.assertRaises(GuardianServiceHostError):
            host.stop()
        self.assertEqual(events, ["listener_stop", "gate_stop", "supervisor_stop"])
        self.assertTrue(host.report().listener_started)
        self.assertFalse(lease.released)

    # Fence path: gate readiness must be published before the bounded
    # listener drain (future done-callbacks race future waiters), yet a
    # failing gate must never skip stopping the physical accept surface.
    def test_fence_publishes_gate_before_listener_and_still_stops_it(self):
        host, lease, listener, events = build_host(
            gate_fence_error=RuntimeError("gate fence stuck"))
        host.start()
        events.clear()
        report = host.owner_fence_lost()
        # Listener stop is initiated first and gate fence published while
        # it drains, so their relative event order is concurrent; both
        # must happen, and supervisor stops last.
        self.assertEqual(sorted(events),
                         ["gate_fence_lost", "listener_stop", "supervisor_stop"])
        self.assertEqual(events[-1], "supervisor_stop")
        self.assertEqual(report.state, GuardianServiceHostState.FENCED)
        self.assertEqual(listener.state, GuardianListenerState.STOPPED)
        self.assertFalse(host.report().listener_started)
        self.assertFalse(lease.released)  # stale lease never released


class _BlockingConnection:
    """connect_server blocks until released, simulating a slow accept."""

    def __init__(self):
        self._handle = 51
        self.state = "created"
        self.entered = threading.Event()
        self.release = threading.Event()

    def connect_server(self, *, timeout_seconds, cancel_event=None):
        self.entered.set()
        self.release.wait(5)
        self.state = "connected"


class _Transport:
    def read_some(self, handle, maximum, timeout_seconds, cancel_event):
        return b"x"

    def write_some(self, handle, data, timeout_seconds, cancel_event):
        return len(data)


class _Offline:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class AcceptedConnectionRaceTests(unittest.TestCase):
    # N-02 / G-02: close() completing during connect must not be resurrected.
    def test_n02_close_during_connect_never_authenticates_or_mints_session(self):
        owner = PipeHandleOwner(51, disconnect=lambda h: None,
                                close_handle=lambda h: None)
        connection = _BlockingConnection()
        factory_calls = []
        accepted = GuardianOfflineAcceptedConnection(
            owner=owner, connection=connection, transport=_Transport(),
            orchestrator_factory=lambda: factory_calls.append(1))
        outcome = {}
        holder = {}

        def construct_and_accept():
            conn = GuardianOfflineAcceptedConnection(
                owner=owner, connection=connection, transport=_Transport(),
                orchestrator_factory=lambda: factory_calls.append(1))
            holder["accepted"] = conn
            try:
                conn.accept_and_authenticate()
                outcome["result"] = "authenticated"
            except BaseException as exc:  # noqa: BLE001
                outcome["result"] = exc

        worker = threading.Thread(target=construct_and_accept)
        worker.start()
        self.assertTrue(connection.entered.wait(5))
        accepted = holder["accepted"]
        # Supervisor close while connect is in flight. Real PipeHandleOwner
        # semantics (Windows): close drains the in-flight connect lease, so
        # it cannot confirm CLOSED until connect returns; with a short
        # budget it times out retryably instead of closing under the lease.
        with self.assertRaises(NamedPipeError):
            accepted.close(timeout_seconds=0.2)
        self.assertNotEqual(accepted.state, AcceptedConnectionState.AUTHENTICATED)
        self.assertEqual(owner.state, owner.CLOSING)  # handle remains owned
        connection.release.set()
        worker.join(5)
        self.assertFalse(worker.is_alive())
        self.assertIsInstance(outcome["result"], GuardianConnectionError)
        self.assertEqual(accepted.state, AcceptedConnectionState.CLOSED)
        self.assertEqual(factory_calls, [])  # orchestrator never constructed
        self.assertEqual(owner.state, owner.CLOSED)

    def test_n02_close_after_mint_revokes_session_instead_of_publishing(self):
        owner = PipeHandleOwner(51, disconnect=lambda h: None,
                                close_handle=lambda h: None)
        offline = _Offline()
        holder = {}

        class Orchestrator:
            def begin_offline_connection(self, *, pipe_handle,
                                         guardian_connection_binding_id):
                # Supervisor close wins after mint, before publish.
                holder["accepted"].close()
                return offline

        class FastConnection:
            _handle = 51
            state = "created"

            def connect_server(self, *, timeout_seconds, cancel_event=None):
                self.state = "connected"

        accepted = GuardianOfflineAcceptedConnection(
            owner=owner, connection=FastConnection(), transport=_Transport(),
            orchestrator_factory=Orchestrator)
        holder["accepted"] = accepted
        with self.assertRaises(GuardianConnectionError):
            accepted.accept_and_authenticate()
        self.assertTrue(offline.closed)  # minted session revoked, not published
        self.assertEqual(accepted.state, AcceptedConnectionState.CLOSED)
        with self.assertRaises(GuardianConnectionError):
            _ = accepted.offline_connection


class FenceBeforeFutureCompletionTests(unittest.TestCase):
    """Dispatch future must not complete before the host fence is observable.

    Regression for the Windows failure where future.result() raised while
    readiness was still READY: concurrent.futures wakes waiters before
    done-callbacks, so fencing from a plain callback races the waiter.
    """

    def test_outer_future_waits_for_fence_then_raises(self):
        from concurrent.futures import Future
        inner = Future()
        fence_entered = threading.Event()
        release_fence = threading.Event()
        fenced = []

        def fence():
            fence_entered.set()
            if not release_fence.wait(5):
                raise TimeoutError("fence release timed out")
            fenced.append(True)

        outer = _fence_before_future_completion(inner, lambda: True, fence)
        completer = threading.Thread(
            target=lambda: inner.set_exception(RuntimeError("guard lost")))
        completer.start()
        self.assertTrue(fence_entered.wait(2))
        # Inner is done and its waiter would already have woken, but the
        # outer future must stay pending until the fence finishes.
        self.assertTrue(inner.done())
        self.assertFalse(outer.done())
        release_fence.set()
        with self.assertRaisesRegex(RuntimeError, "guard lost"):
            outer.result(2)
        self.assertEqual(fenced, [True])  # observable before result() raised
        completer.join(2)

    def test_success_without_fence_passes_through(self):
        from concurrent.futures import Future
        inner = Future()
        outer = _fence_before_future_completion(
            inner, lambda: False,
            lambda: self.fail("fence must not run on healthy completion"))
        inner.set_result(b"ok")
        self.assertEqual(outer.result(2), b"ok")

    def test_fence_error_still_completes_outer_future(self):
        from concurrent.futures import Future
        inner = Future()

        def fence():
            raise RuntimeError("fence blew up")

        outer = _fence_before_future_completion(inner, lambda: True, fence)
        inner.set_exception(ValueError("handler failed"))
        with self.assertRaisesRegex(ValueError, "handler failed"):
            outer.result(2)


class OneShotAndFenceObservabilityTests(unittest.TestCase):
    # N-04 / G-04: a stopped readiness gate refuses restart explicitly.
    def test_n04_stopped_gate_start_raises_one_shot_error(self):
        gate = _DispatchReadinessGate(
            owner_fence=None, authorization_ledger=None, guardian_ledger=None,
            dispatch_supervisor=None, key_provider=None, proof_provider=None,
            session_authority=None)
        gate.stop_accepting()
        self.assertTrue(gate.stop_requested)
        self.assertEqual(gate.state, CompositionReadiness.RECOVERY_ONLY)
        with self.assertRaisesRegex(GuardianCompositionError, "one-shot"):
            gate.start(lease=None)

    def test_n04_consumed_root_start_raises_before_touching_host(self):
        root = object.__new__(GuardianCompositionRoot)
        root._one_shot_consumed = True

        class Gate:
            stop_requested = True

        root._dispatch_gate = Gate()
        self.assertTrue(root.one_shot_consumed)
        with self.assertRaisesRegex(GuardianCompositionError, "one-shot"):
            root.start()

    # N-06 / G-05: fence failures are observable per step, and calling
    # owner_fence_lost again retries only the unconfirmed steps.
    def test_n06_fence_failure_observable_and_retryable(self):
        events = []
        listener = FakeListener(events, stop_error=RuntimeError("still accepting"))
        host, lease, _, _ = build_host(
            listener=listener,
            gate_fence_error=RuntimeError("gate fence stuck"),
            supervisor_error=RuntimeError("supervisor stuck"))
        host.start()
        report = host.owner_fence_lost()
        self.assertEqual(report.state, GuardianServiceHostState.FENCED)
        self.assertFalse(report.fence_fully_confirmed)
        self.assertIs(report.fence_listener_stop_confirmed, False)
        self.assertIs(report.fence_gate_confirmed, False)
        self.assertIs(report.fence_supervisor_confirmed, False)
        joined = " ".join(report.fence_errors)
        self.assertIn("listener stop unconfirmed", joined)
        self.assertIn("still accepting", joined)
        self.assertIn("gate fence stuck", joined)
        self.assertIn("supervisor stuck", joined)
        self.assertTrue(report.listener_started)  # unconfirmed, retained
        self.assertFalse(lease.released)  # stale lease never released

        # Fix the injected failures; retry confirms every step.
        listener.stop_error = None
        host._readiness_gate.fence_error = None
        host._supervisor.stop_error = None
        report = host.owner_fence_lost()
        self.assertTrue(report.fence_fully_confirmed)
        self.assertIs(report.fence_listener_stop_confirmed, True)
        self.assertIs(report.fence_gate_confirmed, True)
        self.assertIs(report.fence_supervisor_confirmed, True)
        self.assertEqual(report.fence_errors, ())
        self.assertFalse(report.listener_started)
        self.assertEqual(listener.state, GuardianListenerState.STOPPED)
        self.assertFalse(lease.released)

        # A further call is a no-op: confirmed steps are not repeated.
        events.clear()
        report = host.owner_fence_lost()
        self.assertTrue(report.fence_fully_confirmed)
        self.assertEqual(events, [])

    def test_n06_clean_fence_reports_fully_confirmed(self):
        host, lease, _, _ = build_host()
        host.start()
        report = host.owner_fence_lost()
        self.assertTrue(report.fence_fully_confirmed)
        self.assertEqual(report.fence_errors, ())
        self.assertFalse(lease.released)


if __name__ == "__main__":
    unittest.main()
