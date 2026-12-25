import queue
import threading
import unittest

from xg_platform.windows_named_pipe import HandshakeRegistry, NamedPipeError, PipeChannel
from xg_platform.windows_pipe_session import gateway_worker_handshake
from unittest.mock import patch
from xg_platform.windows_worker_pipe_client import connect_worker_pipe_session

SERVICE_SID = "S-1-5-80-111-222-333-444-555"
PIPE_NAME = r"\\.\pipe\XGPlatformGateway." + "a" * 32


class DuplexEndpoint:
    def __init__(self, incoming, outgoing):
        self.incoming = incoming
        self.outgoing = outgoing
        self.pending = bytearray()

    def read_some(self, handle, maximum, timeout_seconds, cancel_event):
        if not self.pending:
            try:
                self.pending.extend(self.incoming.get(timeout=timeout_seconds))
            except queue.Empty as exc:
                raise NamedPipeError("fake transport timeout") from exc
        result = bytes(self.pending[:maximum])
        del self.pending[:maximum]
        return result

    def write_some(self, handle, data, timeout_seconds, cancel_event):
        raw = bytes(data)
        self.outgoing.put(raw)
        return len(raw)


class ClientPipeApi:
    def __init__(self, server_pid=4242, close_fails=False):
        self.server_pid = server_pid
        self.close_fails = close_fails
        self.opened = []
        self.closed = []

    def open_client_pipe(self, name):
        self.opened.append(name)
        return 303

    def get_server_pid(self, handle):
        return self.server_pid

    def close(self, handle):
        if self.close_fails:
            raise OSError("injected close failure")
        self.closed.append(handle)


class ServerPipeApi:
    def get_client_pid(self, handle):
        return 5252


class IdentityApi:
    def __init__(self, allowed=True):
        self.allowed = allowed

    def process_has_sid(self, pid, sid):
        return self.allowed and pid == 4242 and sid == SERVICE_SID


class WorkerPipeClientTests(unittest.TestCase):
    def _transport_pair(self):
        worker_to_gateway = queue.Queue()
        gateway_to_worker = queue.Queue()
        worker = DuplexEndpoint(gateway_to_worker, worker_to_gateway)
        gateway = DuplexEndpoint(worker_to_gateway, gateway_to_worker)
        return worker, gateway

    def test_connects_and_authenticates_then_returns_owned_session(self):
        worker_transport, gateway_transport = self._transport_pair()
        client_api = ClientPipeApi()
        worker_result = []
        errors = []

        def gateway():
            try:
                worker_result.append(gateway_worker_handshake(
                    pipe_handle=202, expected_worker_pid=5252, gateway_pid=4242,
                    service_sid=SERVICE_SID, pipe_api=ServerPipeApi(),
                    identity_api=IdentityApi(), registry=HandshakeRegistry(),
                    channel=PipeChannel(202, gateway_transport), timeout_seconds=2,
                ))
            except Exception as exc:
                errors.append(exc)

        # Both ends must share the same one-use registry.
        registry = HandshakeRegistry()

        def gateway_with_shared_registry():
            try:
                worker_result.append(gateway_worker_handshake(
                    pipe_handle=202, expected_worker_pid=5252, gateway_pid=4242,
                    service_sid=SERVICE_SID, pipe_api=ServerPipeApi(),
                    identity_api=IdentityApi(), registry=registry,
                    channel=PipeChannel(202, gateway_transport), timeout_seconds=2,
                ))
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=gateway_with_shared_registry)
        thread.start()
        session = connect_worker_pipe_session(
            pipe_name=PIPE_NAME, worker_pid=5252, expected_gateway_pid=4242,
            service_sid=SERVICE_SID, pipe_api=client_api,
            identity_api=IdentityApi(), transport=worker_transport, timeout_seconds=2,
        )
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(worker_result, [session.request_id])
        self.assertEqual(client_api.opened, [PIPE_NAME])
        session.close()
        self.assertEqual(client_api.closed, [303])

    def test_server_pid_mismatch_closes_client_handle(self):
        client_api = ClientPipeApi(server_pid=9999)
        with self.assertRaises(NamedPipeError):
            connect_worker_pipe_session(
                pipe_name=PIPE_NAME, worker_pid=5252, expected_gateway_pid=4242,
                service_sid=SERVICE_SID, pipe_api=client_api,
                identity_api=IdentityApi(), transport=DuplexEndpoint(queue.Queue(), queue.Queue()),
                timeout_seconds=1,
            )
        self.assertEqual(client_api.closed, [303])

    def test_service_sid_mismatch_closes_client_handle(self):
        client_api = ClientPipeApi()
        with self.assertRaises(NamedPipeError):
            connect_worker_pipe_session(
                pipe_name=PIPE_NAME, worker_pid=5252, expected_gateway_pid=4242,
                service_sid=SERVICE_SID, pipe_api=client_api,
                identity_api=IdentityApi(allowed=False),
                transport=DuplexEndpoint(queue.Queue(), queue.Queue()), timeout_seconds=1,
            )
        self.assertEqual(client_api.closed, [303])

    def test_close_failure_is_not_silently_discarded(self):
        client_api = ClientPipeApi(server_pid=9999, close_fails=True)
        with self.assertRaisesRegex(NamedPipeError, "close was not confirmed"):
            connect_worker_pipe_session(
                pipe_name=PIPE_NAME, worker_pid=5252, expected_gateway_pid=4242,
                service_sid=SERVICE_SID, pipe_api=client_api,
                identity_api=IdentityApi(), transport=DuplexEndpoint(queue.Queue(), queue.Queue()),
                timeout_seconds=1,
            )
        self.assertEqual(getattr(client_api, "_retained_failed_client_handles"), [303])


if __name__ == "__main__":
    unittest.main()

class ServerPipeApi:
    def __init__(self):
        self.created = []
        self.closed = []

    def create_server_pipe(self, name, service_sid):
        self.created.append((name, service_sid))
        return 202

    def get_client_pid(self, handle):
        return 5252


class ServerConnectionApi:
    def __init__(self):
        self.closed = []
        self.disconnected = []

    def create_event(self):
        return 900

    def new_overlapped(self, event):
        return {"event": event}

    def start_connect(self, handle, overlapped):
        return True, 0

    def wait_event(self, event, timeout_ms):
        raise AssertionError("immediate connect must not wait")

    def get_result(self, handle, overlapped, wait):
        return True, 0, 0

    def cancel(self, handle, overlapped):
        return True, 0

    def disconnect_pipe(self, handle):
        self.disconnected.append(handle)
        return True, 0

    def close_handle(self, handle):
        self.closed.append(handle)
        return True


class GatewayPipeBootstrapTests(unittest.TestCase):
    def test_gateway_server_creates_protected_pipe_and_completes_worker_handshake(self):
        from xg_platform.windows_worker_pipe_client import accept_gateway_worker_session

        worker_transport, gateway_transport = WorkerPipeClientTests()._transport_pair()
        server_api = ServerPipeApi()
        connection_api = ServerConnectionApi()
        registry = HandshakeRegistry()
        result = []
        errors = []

        def accept():
            try:
                result.append(accept_gateway_worker_session(
                    pipe_name=PIPE_NAME, expected_worker_pid=5252, gateway_pid=4242,
                    service_sid=SERVICE_SID, registry=registry, pipe_api=server_api,
                    identity_api=IdentityApi(), connection_api=connection_api, transport=gateway_transport,
                    timeout_seconds=2,
                ))
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=accept)
        thread.start()
        worker_api = ClientPipeApi()
        worker = connect_worker_pipe_session(
            pipe_name=PIPE_NAME, worker_pid=5252, expected_gateway_pid=4242,
            service_sid=SERVICE_SID, pipe_api=worker_api,
            identity_api=IdentityApi(), transport=worker_transport, timeout_seconds=2,
        )
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(result), 1)
        server = result[0]
        self.assertEqual(server.request_id, worker.request_id)
        self.assertEqual(server_api.created, [(PIPE_NAME, SERVICE_SID)])
        worker.close()
        server.close()
        self.assertEqual(connection_api.disconnected, [202])
        self.assertIn(202, connection_api.closed)

    def test_gateway_service_identity_is_verified_before_pipe_creation(self):
        from xg_platform.windows_worker_pipe_client import accept_gateway_worker_session

        server_api = ServerPipeApi()
        with self.assertRaisesRegex(NamedPipeError, "pinned service SID"):
            accept_gateway_worker_session(
                pipe_name=PIPE_NAME, expected_worker_pid=5252, gateway_pid=4242,
                service_sid=SERVICE_SID, pipe_api=server_api,
                identity_api=IdentityApi(allowed=False),
                connection_api=ServerConnectionApi(),
                transport=DuplexEndpoint(queue.Queue(), queue.Queue()),
                timeout_seconds=1,
            )
        self.assertEqual(server_api.created, [])

    def test_gateway_rejects_wrong_worker_pid_before_acceptance(self):
        from xg_platform.windows_worker_pipe_client import accept_gateway_worker_session

        _, gateway_transport = WorkerPipeClientTests()._transport_pair()
        server_api = ServerPipeApi()
        connection_api = ServerConnectionApi()
        with self.assertRaises(NamedPipeError):
            accept_gateway_worker_session(
                pipe_name=PIPE_NAME, expected_worker_pid=9999, gateway_pid=4242,
                service_sid=SERVICE_SID, pipe_api=server_api, identity_api=IdentityApi(),
                connection_api=connection_api, transport=gateway_transport,
                timeout_seconds=1,
            )
        self.assertEqual(connection_api.disconnected, [202])
        self.assertIn(202, connection_api.closed)


    def test_authenticates_on_host_owned_pipe_without_creating_another(self):
        from xg_platform.windows_worker_pipe_client import authenticate_gateway_worker_on_pipe
        server_api = ServerPipeApi()
        class OwnedConnection:
            state = "connected"
            def disconnect_server(self): self.state = "disconnected"
            def close_server_handle(self): self.state = "closed"
        connection = OwnedConnection()
        with patch("xg_platform.windows_worker_pipe_client.gateway_worker_handshake", return_value="b" * 32) as handshake:
            session = authenticate_gateway_worker_on_pipe(
                pipe_handle=202, connection=connection, pipe_name=PIPE_NAME,
                expected_worker_pid=5252, gateway_pid=4242, service_sid=SERVICE_SID,
                pipe_api=server_api, identity_api=IdentityApi(),
                transport=DuplexEndpoint(queue.Queue(), queue.Queue()),
            )
        self.assertIs(session._connection, connection)
        self.assertEqual(server_api.created, [])
        self.assertEqual(handshake.call_args.kwargs["pipe_handle"], 202)
        self.assertEqual(session.request_id, "b" * 32)

    def test_gateway_session_close_retries_disconnect_without_losing_connection(self):
        from xg_platform.windows_worker_pipe_client import GatewayPipeSession
        class Connection:
            state = "connected"
            disconnect_calls = 0
            close_calls = 0
            def disconnect_server(self):
                self.disconnect_calls += 1
                if self.disconnect_calls == 1: raise OSError("disconnect retry")
                self.state = "disconnected"
            def close_server_handle(self):
                self.close_calls += 1
                self.state = "closed"
        connection = Connection()
        session = GatewayPipeSession(202, "c" * 32, PipeChannel(202, DuplexEndpoint(queue.Queue(), queue.Queue())), connection)
        with self.assertRaises(OSError): session.close()
        self.assertFalse(session.disconnected)
        self.assertFalse(session.handle_closed)
        session.close()
        self.assertTrue(session.disconnected)
        self.assertTrue(session.handle_closed)
        self.assertEqual((connection.disconnect_calls, connection.close_calls), (2, 1))

    def test_gateway_session_close_retries_handle_close_after_disconnect(self):
        from xg_platform.windows_worker_pipe_client import GatewayPipeSession
        class Connection:
            state = "connected"
            disconnect_calls = 0
            close_calls = 0
            def disconnect_server(self):
                self.disconnect_calls += 1
                self.state = "disconnected"
            def close_server_handle(self):
                self.close_calls += 1
                if self.close_calls == 1: raise OSError("close retry")
                self.state = "closed"
        connection = Connection()
        session = GatewayPipeSession(202, "d" * 32, PipeChannel(202, DuplexEndpoint(queue.Queue(), queue.Queue())), connection)
        with self.assertRaises(OSError): session.close()
        self.assertTrue(session.disconnected)
        self.assertFalse(session.handle_closed)
        session.close()
        self.assertEqual((connection.disconnect_calls, connection.close_calls), (1, 2))
        self.assertTrue(session.handle_closed)
