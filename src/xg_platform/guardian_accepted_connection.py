"""Offline Guardian accepted-connection composition contract.

This adapter composes an already-created Guardian-owned Pipe handle with
connect, peer authentication, handshake and byte transport. It is not a
production listener or SCM service.
"""
from __future__ import annotations

import secrets
import threading
from enum import Enum

from .guardian_connection_orchestrator import (
    GuardianConnectionError,
    GuardianOfflineConnectionOrchestrator,
)
from .windows_pipe_handle_owner import (
    OwnedPipeConnection,
    OwnedPipeTransport,
    PipeHandleOwner,
)


class AcceptedConnectionState(Enum):
    CREATED = "CREATED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    AUTHENTICATED = "AUTHENTICATED"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"
    FAILED = "FAILED"


class GuardianOfflineAcceptedConnection:
    """One worker-thread-bound lifecycle around a single Guardian Pipe owner.

    orchestrator_factory is invoked only after ConnectNamedPipe completes and
    on the same thread that created this object. It must construct the
    PipeClientImpersonationGuard there, not on a service/startup thread.
    """

    def __init__(self, *, owner: PipeHandleOwner, connection, transport,
                 orchestrator_factory):
        if not isinstance(owner, PipeHandleOwner):
            raise GuardianConnectionError("Guardian PipeHandleOwner is required")
        if not callable(orchestrator_factory):
            raise GuardianConnectionError("same-thread orchestrator factory is required")
        self._owner = owner
        self._connection = OwnedPipeConnection(owner, connection)
        self._transport = OwnedPipeTransport(owner, transport)
        self._orchestrator_factory = orchestrator_factory
        self._thread_ident = threading.get_ident()
        self._state = AcceptedConnectionState.CREATED
        self._offline_connection = None
        self._binding_id = None
        self._lock = threading.RLock()
        self._close_lock = threading.Lock()

    @property
    def state(self):
        with self._lock:
            return self._state

    @property
    def binding_id(self):
        with self._lock:
            return self._binding_id

    @property
    def transport(self):
        self._assert_thread()
        with self._lock:
            state = self._state
        if state is not AcceptedConnectionState.AUTHENTICATED:
            raise GuardianConnectionError("authenticated connection is required before transport use")
        return self._transport

    @property
    def offline_connection(self):
        self._assert_thread()
        with self._lock:
            state = self._state
        if state is not AcceptedConnectionState.AUTHENTICATED:
            raise GuardianConnectionError("authenticated Guardian connection is not available")
        return self._offline_connection

    def _assert_thread(self):
        if threading.get_ident() != self._thread_ident:
            raise GuardianConnectionError("accepted connection must remain on its dedicated IPC thread")

    def accept_and_authenticate(self, *, connect_timeout_seconds=5.0,
                                cancel_event=None):
        self._assert_thread()
        with self._lock:
            if self._state is not AcceptedConnectionState.CREATED:
                raise GuardianConnectionError("accepted connection lifecycle already started")
            self._state = AcceptedConnectionState.CONNECTING
        try:
            self._connection.connect_server(
                timeout_seconds=connect_timeout_seconds,
                cancel_event=cancel_event,
            )
            # G-02: a supervisor close() may have won while connect was in
            # flight. Never resurrect a CLOSING/CLOSED connection.
            with self._lock:
                if self._state is not AcceptedConnectionState.CONNECTING:
                    raise GuardianConnectionError(
                        "accepted connection was closed during connect; aborting authentication")
                self._state = AcceptedConnectionState.CONNECTED
            # Construct the impersonation guard after accept, on the actual
            # dedicated connection thread, never on a service startup thread.
            orchestrator = self._orchestrator_factory()
            if (not isinstance(orchestrator, GuardianOfflineConnectionOrchestrator)
                    and not callable(getattr(orchestrator, "begin_offline_connection", None))):
                raise GuardianConnectionError("offline Guardian orchestrator contract is incomplete")
            with self._lock:
                if self._state is not AcceptedConnectionState.CONNECTED:
                    raise GuardianConnectionError(
                        "accepted connection was closed before authentication; aborting")
            binding_id = secrets.token_hex(16)
            offline = orchestrator.begin_offline_connection(
                pipe_handle=self._owner.handle,
                guardian_connection_binding_id=binding_id,
            )
            with self._lock:
                if self._state is not AcceptedConnectionState.CONNECTED:
                    publish = False
                else:
                    publish = True
                    self._binding_id = binding_id
                    self._offline_connection = offline
                    self._state = AcceptedConnectionState.AUTHENTICATED
            if not publish:
                # Close won after the session was minted: revoke it instead
                # of publishing on a closing/closed handle (G-02).
                try:
                    offline.close()
                except BaseException:
                    pass
                raise GuardianConnectionError(
                    "accepted connection was closed during authentication; session revoked")
            return offline
        except BaseException as exc:
            with self._lock:
                # Do not overwrite a close() outcome (CLOSING/CLOSED).
                if self._state not in (AcceptedConnectionState.CLOSING,
                                       AcceptedConnectionState.CLOSED):
                    self._state = AcceptedConnectionState.FAILED
            try:
                self.close()
            except BaseException as cleanup_error:
                if hasattr(exc, "add_note"):
                    exc.add_note(
                        "Guardian accepted-connection cleanup also failed: "
                        + type(cleanup_error).__name__
                    )
            raise

    def close(self, timeout_seconds=5.0):
        # The owner may be closed by a supervisor thread, but close attempts
        # are serialized and a timed-out drain remains retryable.
        with self._close_lock:
            with self._lock:
                if self._state is AcceptedConnectionState.CLOSED:
                    return
                self._state = AcceptedConnectionState.CLOSING
                offline = self._offline_connection

            primary = None
            if offline is not None:
                try:
                    offline.close()
                except BaseException as exc:
                    primary = exc
                else:
                    with self._lock:
                        if self._offline_connection is offline:
                            self._offline_connection = None

            try:
                self._owner.close(timeout_seconds)
            except BaseException as exc:
                if primary is None:
                    primary = exc

            owner_closed = self._owner.state is PipeHandleOwner.CLOSED
            with self._lock:
                offline_closed = self._offline_connection is None
                if owner_closed and offline_closed and primary is None:
                    self._state = AcceptedConnectionState.CLOSED
                else:
                    self._state = AcceptedConnectionState.FAILED

            if primary is not None:
                raise primary
            if not owner_closed or not offline_closed:
                raise GuardianConnectionError("Guardian accepted-connection cleanup is not confirmed")
