import threading
import time
import unittest

from xg_platform.guardian_accepted_connection import (
    AcceptedConnectionState, GuardianOfflineAcceptedConnection,
)
from xg_platform.guardian_connection_orchestrator import GuardianConnectionError
from xg_platform.windows_named_pipe import NamedPipeError
from xg_platform.windows_pipe_handle_owner import PipeHandleOwner
from xg_platform.windows_resource_acquisition import PipeResourceBundle


class FakeConnection:
    def __init__(self, handle=51, fail=False):
        self._handle = handle
        self.resource_bundle = PipeResourceBundle(handle, object())
        self.state = "created"
        self.fail = fail
        self.cancel_seen = False
    def connect_server(self, *, timeout_seconds, cancel_event=None):
        if self.fail:
            raise NamedPipeError("connect failed")
        self.cancel_seen = bool(cancel_event and cancel_event.is_set())
        self.state = "connected"


class FakeTransport:
    def read_some(self, handle, maximum, timeout_seconds, cancel_event):
        return b"x"
    def write_some(self, handle, data, timeout_seconds, cancel_event):
        return len(data)


class FakeOffline:
    def __init__(self):
        self.closed = False
    def close(self):
        self.closed = True


class FakeOrchestrator:
    def __init__(self):
        self.thread = threading.get_ident()
        self.calls = []
        self.offline = FakeOffline()
    def begin_offline_connection(self, *, pipe_handle, guardian_connection_binding_id):
        if threading.get_ident() != self.thread:
            raise GuardianConnectionError("thread mismatch")
        self.calls.append((pipe_handle, guardian_connection_binding_id))
        return self.offline


class AcceptedConnectionTests(unittest.TestCase):
    def make(self, *, connect_fail=False, orchestrator_fail=False,
             disconnect=None, close=None):
        calls = []
        def on_disconnect(handle):
            calls.append(("disconnect", handle))
            if disconnect:
                disconnect(handle)
        def on_close(handle):
            calls.append(("close", handle))
            if close:
                close(handle)
        owner = PipeHandleOwner(51, disconnect=on_disconnect, close_handle=on_close)
        raw = FakeConnection(fail=connect_fail)
        orchestrator = FakeOrchestrator()
        def factory():
            if orchestrator_fail:
                raise RuntimeError("guard factory failed")
            return orchestrator
        accepted = GuardianOfflineAcceptedConnection(
            owner=owner, connection=raw, transport=FakeTransport(),
            orchestrator_factory=factory,
        )
        return accepted, owner, raw, orchestrator, calls

    def test_connect_then_same_thread_identity_capture_and_binding(self):
        accepted, owner, raw, orchestrator, calls = self.make()
        offline = accepted.accept_and_authenticate()
        self.assertIs(offline, orchestrator.offline)
        self.assertEqual(accepted.state, AcceptedConnectionState.AUTHENTICATED)
        self.assertEqual(len(accepted.binding_id), 32)
        self.assertEqual(orchestrator.calls, [(51, accepted.binding_id)])
        self.assertEqual(accepted.transport.read_some(51, 1, 1.0, threading.Event()), b"x")
        accepted.close()
        self.assertTrue(offline.closed)
        self.assertEqual(owner.state, owner.CLOSED)
        self.assertEqual(calls, [("disconnect", 51), ("close", 51)])

    def test_connection_handle_mismatch_rejected_before_accept(self):
        calls = []
        owner = PipeHandleOwner(52, disconnect=lambda h: calls.append("d"),
                                close_handle=lambda h: calls.append("c"))
        with self.assertRaisesRegex(NamedPipeError, "does not match"):
            GuardianOfflineAcceptedConnection(
                owner=owner, connection=FakeConnection(53),
                transport=FakeTransport(), orchestrator_factory=FakeOrchestrator,
            )
        self.assertEqual(calls, [])
        owner.close()

    def test_connect_failure_closes_owner_and_never_authenticates(self):
        accepted, owner, raw, orchestrator, calls = self.make(connect_fail=True)
        with self.assertRaisesRegex(NamedPipeError, "connect failed"):
            accepted.accept_and_authenticate()
        self.assertEqual(accepted.state, AcceptedConnectionState.CLOSED)
        self.assertEqual(orchestrator.calls, [])
        self.assertEqual(owner.state, owner.CLOSED)
        self.assertEqual(calls, [("disconnect", 51), ("close", 51)])

    def test_guard_factory_failure_closes_owner(self):
        accepted, owner, raw, orchestrator, calls = self.make(orchestrator_fail=True)
        with self.assertRaisesRegex(RuntimeError, "guard factory failed"):
            accepted.accept_and_authenticate()
        self.assertEqual(accepted.state, AcceptedConnectionState.CLOSED)
        self.assertEqual(owner.state, owner.CLOSED)
        self.assertEqual(calls, [("disconnect", 51), ("close", 51)])

    def test_cross_thread_accept_and_transport_are_rejected(self):
        accepted, owner, raw, orchestrator, calls = self.make()
        errors = []
        t = threading.Thread(target=lambda: self._capture(errors, accepted.accept_and_authenticate))
        t.start()
        t.join(1)
        self.assertEqual(len(errors), 1)
        self.assertRegex(str(errors[0]), "dedicated IPC thread")
        self.assertEqual(accepted.state, AcceptedConnectionState.CREATED)
        accepted.close()
        self.assertEqual(owner.state, owner.CLOSED)

    def test_duplicate_accept_rejected_without_second_connect(self):
        accepted, owner, raw, orchestrator, calls = self.make()
        accepted.accept_and_authenticate()
        with self.assertRaisesRegex(GuardianConnectionError, "already started"):
            accepted.accept_and_authenticate()
        self.assertEqual(len(orchestrator.calls), 1)
        accepted.close()

    def test_close_timeout_can_be_retried_after_active_io_drains(self):
        accepted, owner, raw, orchestrator, calls = self.make()
        accepted.accept_and_authenticate()
        lease = owner.acquire_io(threading.Event())
        with self.assertRaisesRegex(NamedPipeError, "timed out draining"):
            accepted.close(timeout_seconds=0.01)
        self.assertEqual(accepted.state, AcceptedConnectionState.FAILED)
        self.assertEqual(owner.state, owner.CLOSING)
        self.assertEqual(calls, [])
        lease.release()
        accepted.close(timeout_seconds=1.0)
        self.assertEqual(accepted.state, AcceptedConnectionState.CLOSED)
        self.assertEqual(owner.state, owner.CLOSED)
        self.assertTrue(orchestrator.offline.closed)
        self.assertEqual(calls, [("disconnect", 51), ("close", 51)])

    @staticmethod
    def _capture(errors, fn):
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)


if __name__ == "__main__":
    unittest.main()
