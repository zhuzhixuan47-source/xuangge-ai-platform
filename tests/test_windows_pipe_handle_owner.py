import threading
import time
import unittest

from xg_platform.windows_named_pipe import NamedPipeError
from xg_platform.windows_pipe_handle_owner import PipeHandleOwner, PipeHandleState, OwnedPipeConnection
from xg_platform.windows_resource_acquisition import PipeResourceBundle


class OwnerTests(unittest.TestCase):
    def make_owner(self, *, disconnect=None, close=None):
        calls = []
        def do_disconnect(handle):
            calls.append(("disconnect", handle))
            if disconnect: disconnect(handle)
        def do_close(handle):
            calls.append(("close", handle))
            if close: close(handle)
        return PipeHandleOwner(41, disconnect=do_disconnect, close_handle=do_close), calls

    def test_close_waits_for_active_lease_and_rejects_new_lease(self):
        owner, calls = self.make_owner()
        entered, release = threading.Event(), threading.Event()
        def worker():
            with owner.acquire_io(threading.Event()):
                entered.set(); release.wait(2)
        t = threading.Thread(target=worker); t.start()
        self.assertTrue(entered.wait(1))
        errors = []
        closer = threading.Thread(target=lambda: self._capture(errors, owner.close, 1.5))
        closer.start()
        deadline = time.monotonic() + 1
        while not owner.cancellation_event.is_set() and time.monotonic() < deadline: time.sleep(.001)
        self.assertTrue(owner.cancellation_event.is_set())
        with self.assertRaises(NamedPipeError): owner.acquire_io(threading.Event())
        self.assertEqual(calls, [])
        release.set(); t.join(1); closer.join(1)
        self.assertEqual(errors, [])
        self.assertEqual(owner.state, PipeHandleState.CLOSED)
        self.assertEqual(calls, [("disconnect", 41), ("close", 41)])

    def test_close_timeout_keeps_owner_and_can_retry_after_drain(self):
        owner, calls = self.make_owner()
        lease = owner.acquire_io(threading.Event())
        with self.assertRaisesRegex(NamedPipeError, "timed out draining"): owner.close(.01)
        self.assertEqual(owner.state, PipeHandleState.CLOSING)
        self.assertEqual(calls, [])
        lease.release(); owner.close()
        self.assertEqual(owner.state, PipeHandleState.CLOSED)
        self.assertEqual(len(calls), 2)

    def test_double_release_is_exactly_once(self):
        owner, _ = self.make_owner()
        lease = owner.acquire_io(threading.Event())
        self.assertEqual(owner.active_operations, 1)
        lease.release(); lease.release()
        self.assertEqual(owner.active_operations, 0)
        owner.close()

    def test_exception_cleanup_releases_lease(self):
        owner, _ = self.make_owner()
        with self.assertRaisesRegex(RuntimeError, "boom"):
            with owner.operation(41): raise RuntimeError("boom")
        self.assertEqual(owner.active_operations, 0); owner.close()

    def test_wrong_handle_rejected(self):
        owner, calls = self.make_owner()
        with self.assertRaises(NamedPipeError):
            with owner.operation(42): pass
        self.assertEqual(calls, []); owner.close()

    def test_disconnect_failure_quarantines_without_close_or_retry(self):
        def fail(_): raise OSError("disconnect")
        owner, calls = self.make_owner(disconnect=fail)
        with self.assertRaisesRegex(NamedPipeError, "quarantined"): owner.close()
        self.assertEqual(owner.state, PipeHandleState.QUARANTINED)
        self.assertEqual(calls, [("disconnect", 41)])
        with self.assertRaisesRegex(NamedPipeError, "quarantined"): owner.close()
        self.assertEqual(calls, [("disconnect", 41)])

    def test_close_failure_quarantines_without_double_close(self):
        def fail(_): raise OSError("close")
        owner, calls = self.make_owner(close=fail)
        with self.assertRaisesRegex(NamedPipeError, "not retried"): owner.close()
        self.assertEqual(owner.state, PipeHandleState.QUARANTINED)
        with self.assertRaises(NamedPipeError): owner.close()
        self.assertEqual(calls, [("disconnect", 41), ("close", 41)])

    def test_concurrent_close_serializes_native_teardown(self):
        entered, release = threading.Event(), threading.Event()
        def slow_disconnect(_): entered.set(); release.wait(2)
        owner, calls = self.make_owner(disconnect=slow_disconnect)
        errors = []
        t1 = threading.Thread(target=lambda: self._capture(errors, owner.close))
        t2 = threading.Thread(target=lambda: self._capture(errors, owner.close))
        t1.start(); self.assertTrue(entered.wait(1)); t2.start(); time.sleep(.02)
        self.assertEqual(calls, [("disconnect", 41)])
        release.set(); t1.join(1); t2.join(1)
        self.assertEqual(errors, [])
        self.assertEqual(owner.state, PipeHandleState.CLOSED)
        self.assertEqual(calls, [("disconnect", 41), ("close", 41)])

    def test_close_is_idempotent(self):
        owner, calls = self.make_owner()
        owner.close(); owner.close(); owner.shutdown()
        self.assertEqual(owner.state, PipeHandleState.CLOSED)
        self.assertEqual(calls, [("disconnect", 41), ("close", 41)])

    def test_owned_connection_leases_connect_and_close_cancels_then_drains(self):
        owner, calls = self.make_owner()
        class FakeConnection:
            pipe_handle = 41
            state = "connecting"
            def __init__(self): self.started = threading.Event(); self.finished = False
            def connect_server(self, *, timeout_seconds, cancel_event):
                self.started.set()
                deadline = time.monotonic() + 1
                while not cancel_event.is_set() and time.monotonic() < deadline: time.sleep(.001)
                self.finished = True
                self.state = "cancelled"
        raw = FakeConnection()
        wrapped = OwnedPipeConnection(owner, raw)
        errors = []
        t = threading.Thread(target=lambda: self._capture(errors, wrapped.connect_server))
        t.start(); self.assertTrue(raw.started.wait(1))
        self.assertEqual(owner.active_operations, 1)
        owner.close(1)
        t.join(1)
        self.assertEqual(errors, [])
        self.assertTrue(raw.finished)
        self.assertEqual(owner.active_operations, 0)
        self.assertEqual(owner.state, PipeHandleState.CLOSED)
        self.assertEqual(calls, [("disconnect", 41), ("close", 41)])
        self.assertFalse(hasattr(wrapped, "close_server_handle"))
        self.assertFalse(hasattr(wrapped, "disconnect_server"))


    def test_owner_waits_for_unresolved_overlapped_bundle_before_native_close(self):
        owner, calls = self.make_owner()
        bundle = PipeResourceBundle(41, object())
        owner.bind_resource_bundle(bundle)
        self.assertEqual(bundle.acquisition.owner, "pipe-handle-owner")
        bundle.register_operation("pending-connect")
        with self.assertRaisesRegex(NamedPipeError, "timed out draining"):
            owner.close(.02)
        self.assertEqual(owner.state, PipeHandleState.CLOSING)
        self.assertEqual(calls, [])
        with self.assertRaises(Exception):
            bundle.register_operation("late-operation")
        bundle.release_operation("pending-connect")
        owner.close()
        self.assertEqual(owner.state, PipeHandleState.CLOSED)
        self.assertEqual(bundle.state, "closed")
        self.assertTrue(bundle.acquisition.released)
        self.assertEqual(calls, [("disconnect", 41), ("close", 41)])


    def test_resource_bundle_transfer_failure_after_commit_quarantines_owner(self):
        owner, calls = self.make_owner()
        bundle = PipeResourceBundle(41, object())
        transfer = bundle.acquisition.transfer
        def transfer_then_interrupt(expected, new):
            transfer(expected, new)
            raise KeyboardInterrupt("transfer acknowledgement lost")
        bundle.acquisition.transfer = transfer_then_interrupt
        with self.assertRaisesRegex(NamedPipeError, "quarantined"):
            owner.bind_resource_bundle(bundle)
        self.assertEqual(bundle.acquisition.owner, "pipe-handle-owner")
        self.assertEqual(owner.state, PipeHandleState.QUARANTINED)
        with self.assertRaisesRegex(NamedPipeError, "quarantined"):
            owner.close()
        self.assertEqual(calls, [])

    def test_resource_bundle_quiescence_error_quarantines_without_native_close(self):
        owner, calls = self.make_owner()
        bundle = PipeResourceBundle(41, object())
        owner.bind_resource_bundle(bundle)
        def unknown_state():
            raise RuntimeError("ledger unavailable")
        bundle.is_quiescent = unknown_state
        with self.assertRaisesRegex(NamedPipeError, "ledger state is unknown"):
            owner.close()
        self.assertEqual(owner.state, PipeHandleState.QUARANTINED)
        self.assertEqual(calls, [])

    def test_owned_connection_binds_its_resource_bundle_to_owner(self):
        owner, calls = self.make_owner()
        bundle = PipeResourceBundle(41, object())
        class FakeConnection:
            pipe_handle = 41
            resource_bundle = bundle
            state = "created"
            def connect_server(self, **kwargs): pass
        OwnedPipeConnection(owner, FakeConnection())
        bundle.register_operation("retained-event")
        with self.assertRaisesRegex(NamedPipeError, "timed out draining"):
            owner.close(.02)
        self.assertEqual(calls, [])
        bundle.release_operation("retained-event")
        owner.close()
        self.assertEqual(bundle.state, "closed")
        self.assertTrue(bundle.acquisition.released)

    def test_owned_connection_rejects_mismatched_handle(self):
        owner, calls = self.make_owner()
        class FakeConnection:
            pipe_handle = 42
            def connect_server(self, **kwargs): pass
        with self.assertRaisesRegex(NamedPipeError, "does not match"):
            OwnedPipeConnection(owner, FakeConnection())
        self.assertEqual(calls, [])
        owner.close()

    @staticmethod
    def _capture(errors, fn, *args):
        try: fn(*args)
        except BaseException as exc: errors.append(exc)



    def test_owned_transport_lease_drains_before_native_close(self):
        from xg_platform.windows_pipe_handle_owner import OwnedPipeTransport
        owner, calls = self.make_owner()
        class FakeTransport:
            def __init__(self): self.started = threading.Event(); self.cancel_seen = False
            def read_some(self, handle, maximum, timeout_seconds, cancel_event):
                self.started.set()
                deadline = time.monotonic() + 1
                while not cancel_event.is_set() and time.monotonic() < deadline:
                    time.sleep(.001)
                self.cancel_seen = cancel_event.is_set()
                return b""
            def write_some(self, handle, data, timeout_seconds, cancel_event): return len(data)
        raw = FakeTransport()
        wrapped = OwnedPipeTransport(owner, raw)
        errors = []
        t = threading.Thread(target=lambda: self._capture(
            errors, wrapped.read_some, 41, 32, 1.0, threading.Event()))
        t.start()
        self.assertTrue(raw.started.wait(1))
        self.assertEqual(owner.active_operations, 1)
        owner.close(1)
        t.join(1)
        self.assertEqual(errors, [])
        self.assertTrue(raw.cancel_seen)
        self.assertEqual(owner.active_operations, 0)
        self.assertEqual(calls, [("disconnect", 41), ("close", 41)])

    def test_owned_transport_rejects_mismatched_handle_before_call(self):
        from xg_platform.windows_pipe_handle_owner import OwnedPipeTransport
        owner, calls = self.make_owner()
        class FakeTransport:
            def __init__(self): self.calls = 0
            def read_some(self, *args): self.calls += 1
            def write_some(self, *args): self.calls += 1
        raw = FakeTransport()
        wrapped = OwnedPipeTransport(owner, raw)
        with self.assertRaisesRegex(NamedPipeError, "does not match"):
            wrapped.read_some(42, 8, 1.0, threading.Event())
        self.assertEqual(raw.calls, 0)
        self.assertEqual(owner.active_operations, 0)
        owner.close()
        self.assertEqual(calls, [("disconnect", 41), ("close", 41)])

    def test_owned_transport_exception_releases_lease(self):
        from xg_platform.windows_pipe_handle_owner import OwnedPipeTransport
        owner, _ = self.make_owner()
        class FakeTransport:
            def read_some(self, *args): raise RuntimeError("transport failure")
            def write_some(self, *args): raise RuntimeError("transport failure")
        wrapped = OwnedPipeTransport(owner, FakeTransport())
        with self.assertRaisesRegex(RuntimeError, "transport failure"):
            wrapped.read_some(41, 8, 1.0, threading.Event())
        self.assertEqual(owner.active_operations, 0)
        owner.close()

if __name__ == "__main__": unittest.main()
