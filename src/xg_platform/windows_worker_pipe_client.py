"""Worker-side Named Pipe session bootstrap.

This is an opt-in composition layer only. It does not alter the current Worker
entry point or activate IPC in the production executor.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .windows_named_pipe import (
    HandshakeRegistry, NamedPipeError, PipeChannel, validate_session_pipe_name,
)
from .windows_pipe_session import gateway_worker_handshake, worker_gateway_handshake
from .windows_pipe_transport import Win32OverlappedTransport
from .windows_service_identity import _Win32IdentityApi


@dataclass
class WorkerPipeSession:
    """Authenticated Worker session; caller owns its lifetime after connect."""
    pipe_handle: int
    request_id: str
    channel: PipeChannel
    _pipe_api: Any
    _closed: bool = False

    def close(self) -> None:
        if self._closed:
            raise NamedPipeError("Worker Pipe session is already closed")
        self._pipe_api.close(self.pipe_handle)
        self._closed = True


def connect_worker_pipe_session(
    *,
    pipe_name: str,
    worker_pid: int,
    expected_gateway_pid: int,
    service_sid: str,
    pipe_api: Any | None = None,
    identity_api: Any | None = None,
    transport: Any | None = None,
    timeout_seconds: float = 5.0,
) -> WorkerPipeSession:
    """Open, authenticate, and return a Worker session using injected adapters.

    The default adapters bind Win32 APIs only when called. A failed handshake
    closes the client handle; if close itself fails, the handle is retained in
    a process-local quarantine list rather than being silently forgotten.
    """
    validate_session_pipe_name(pipe_name)
    if type(worker_pid) is not int or worker_pid <= 0:
        raise NamedPipeError("invalid Worker PID")
    if type(expected_gateway_pid) is not int or expected_gateway_pid <= 0:
        raise NamedPipeError("invalid expected Gateway PID")
    if pipe_api is None:
        from .windows_named_pipe import _Win32NamedPipeApi
        pipe_api = _Win32NamedPipeApi()
    if identity_api is None:
        identity_api = _Win32IdentityApi()
    if transport is None:
        transport = Win32OverlappedTransport()

    handle = pipe_api.open_client_pipe(pipe_name)
    if type(handle) is not int or handle <= 0:
        raise NamedPipeError("Named Pipe client returned an invalid handle")
    channel = PipeChannel(handle, transport)
    try:
        request_id = worker_gateway_handshake(
            pipe_handle=handle,
            worker_pid=worker_pid,
            expected_gateway_pid=expected_gateway_pid,
            service_sid=service_sid,
            pipe_api=pipe_api,
            identity_api=identity_api,
            channel=channel,
            timeout_seconds=timeout_seconds,
        )
        return WorkerPipeSession(handle, request_id, channel, pipe_api)
    except BaseException as primary:
        try:
            pipe_api.close(handle)
        except BaseException as cleanup:
            retained = getattr(pipe_api, "_retained_failed_client_handles", None)
            if retained is None:
                retained = []
                try:
                    setattr(pipe_api, "_retained_failed_client_handles", retained)
                except BaseException:
                    retained = None
            if retained is not None:
                retained.append(handle)
            raise NamedPipeError(
                "Worker handshake failed and client Pipe handle close was not confirmed"
            ) from cleanup
        raise primary

@dataclass
class GatewayPipeSession:
    """Connected server endpoint with independently retryable resource states."""
    pipe_handle: int
    request_id: str
    channel: PipeChannel
    _connection: Any
    _disconnected: bool = False
    _handle_closed: bool = False

    @property
    def disconnected(self) -> bool:
        return self._disconnected

    @property
    def handle_closed(self) -> bool:
        return self._handle_closed

    def close(self) -> None:
        # Do not lose the connection object or mark a resource released until its
        # native operation explicitly confirms success. A caller may retry close.
        if self._handle_closed:
            return
        if not self._disconnected:
            self._connection.disconnect_server()
            self._disconnected = True
        self._connection.close_server_handle()
        self._handle_closed = True


def authenticate_gateway_worker_on_pipe(
    *,
    pipe_handle: int,
    connection: Any,
    pipe_name: str,
    expected_worker_pid: int,
    gateway_pid: int,
    service_sid: str,
    registry: HandshakeRegistry | None = None,
    pipe_api: Any,
    identity_api: Any,
    transport: Any,
    timeout_seconds: float = 5.0,
) -> GatewayPipeSession:
    """Authenticate on a server Pipe handle and connection owned by the caller.

    This is the Host/Guardian integration seam: it NEVER creates a Pipe, calls
    ConnectNamedPipe, disconnects, or closes a native handle. The exact same
    handle/connection created and retained by the Host are used for PID checks
    and the bidirectional handshake.
    """
    from .windows_service_identity import ServiceIdentity, validate_service_sid

    validate_session_pipe_name(pipe_name)
    if type(pipe_handle) is not int or pipe_handle <= 0:
        raise NamedPipeError("invalid pre-created server Pipe handle")
    if type(expected_worker_pid) is not int or expected_worker_pid <= 0:
        raise NamedPipeError("invalid expected Worker PID")
    if type(gateway_pid) is not int or gateway_pid <= 0:
        raise NamedPipeError("invalid Gateway PID")
    service_sid = validate_service_sid(service_sid)
    if connection is None or getattr(connection, "state", None) != "connected":
        raise NamedPipeError("caller-owned Pipe connection must already be connected")
    try:
        ServiceIdentity().assert_process_is_service(gateway_pid, service_sid, identity_api)
    except Exception as exc:
        raise NamedPipeError("Gateway process does not hold the pinned service SID") from exc
    if registry is None:
        registry = HandshakeRegistry()
    channel = PipeChannel(pipe_handle, transport)
    request_id = gateway_worker_handshake(
        pipe_handle=pipe_handle, expected_worker_pid=expected_worker_pid,
        gateway_pid=gateway_pid, service_sid=service_sid,
        pipe_api=pipe_api, identity_api=identity_api, registry=registry,
        channel=channel, timeout_seconds=timeout_seconds,
    )
    return GatewayPipeSession(pipe_handle, request_id, channel, connection)


def accept_gateway_worker_session(
    *,
    pipe_name: str,
    expected_worker_pid: int,
    gateway_pid: int,
    service_sid: str,
    registry: HandshakeRegistry | None = None,
    pipe_api: Any | None = None,
    identity_api: Any | None = None,
    connection_api: Any | None = None,
    transport: Any | None = None,
    timeout_seconds: float = 5.0,
) -> GatewayPipeSession:
    """Standalone opt-in convenience wrapper; Host should use the on-pipe seam.

    Creates one protected server Pipe, connects it, then delegates authentication
    without creating another Pipe. The caller retains the returned session.
    """
    from .windows_named_pipe import _Win32NamedPipeApi
    from .windows_pipe_connection import Win32PipeConnection
    from .windows_service_identity import _Win32IdentityApi, validate_service_sid

    validate_session_pipe_name(pipe_name)
    if type(expected_worker_pid) is not int or expected_worker_pid <= 0:
        raise NamedPipeError("invalid expected Worker PID")
    if type(gateway_pid) is not int or gateway_pid <= 0:
        raise NamedPipeError("invalid Gateway PID")
    service_sid = validate_service_sid(service_sid)
    if identity_api is None:
        identity_api = _Win32IdentityApi()
    if pipe_api is None:
        pipe_api = _Win32NamedPipeApi()
    if connection_api is None:
        from .windows_pipe_connection import _CtypesPipeConnectionApi
        connection_api = _CtypesPipeConnectionApi()
    if transport is None:
        transport = Win32OverlappedTransport()

    # Verify identity before creating the server endpoint.
    from .windows_service_identity import ServiceIdentity
    try:
        ServiceIdentity().assert_process_is_service(gateway_pid, service_sid, identity_api)
    except Exception as exc:
        raise NamedPipeError("Gateway process does not hold the pinned service SID") from exc

    handle = pipe_api.create_server_pipe(pipe_name, service_sid)
    if type(handle) is not int or handle <= 0:
        raise NamedPipeError("Named Pipe server returned an invalid handle")
    connection = Win32PipeConnection(handle, connection_api)
    try:
        connection.connect_server(timeout_seconds=timeout_seconds)
        return authenticate_gateway_worker_on_pipe(
            pipe_handle=handle, connection=connection, pipe_name=pipe_name,
            expected_worker_pid=expected_worker_pid, gateway_pid=gateway_pid,
            service_sid=service_sid, registry=registry, pipe_api=pipe_api,
            identity_api=identity_api, transport=transport,
            timeout_seconds=timeout_seconds,
        )
    except BaseException as primary:
        try:
            if connection.state == "connected":
                connection.disconnect_server()
            if connection.state not in {"connecting", "closed"}:
                connection.close_server_handle()
        except BaseException as cleanup:
            retained = getattr(pipe_api, "_retained_failed_server_sessions", None)
            if retained is None:
                retained = []
                try:
                    setattr(pipe_api, "_retained_failed_server_sessions", retained)
                except BaseException:
                    retained = None
            if retained is not None:
                retained.append((handle, connection))
            raise NamedPipeError(
                "Gateway handshake failed and server Pipe cleanup was not confirmed"
            ) from cleanup
        raise primary
