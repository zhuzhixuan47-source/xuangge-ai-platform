"""Single owner for a Windows Named Pipe handle and its in-flight I/O."""
from __future__ import annotations
import os
import threading
import time
from contextlib import contextmanager
from enum import Enum
from .windows_named_pipe import NamedPipeError


class Win32PipeHandleApi:
    ERROR_PIPE_NOT_CONNECTED = 233
    def __init__(self):
        if os.name != "nt":
            raise NamedPipeError("Windows Pipe handle teardown requires Windows")
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.DisconnectNamedPipe.restype = wintypes.BOOL
        self.kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        self.kernel32.CloseHandle.restype = wintypes.BOOL
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    def disconnect(self, handle: int):
        if not self.kernel32.DisconnectNamedPipe(handle):
            error = self.ctypes.get_last_error()
            if error == self.ERROR_PIPE_NOT_CONNECTED:
                return
            raise NamedPipeError(f"DisconnectNamedPipe failed (winerror={error})")
    def close(self, handle: int):
        if not self.kernel32.CloseHandle(handle):
            raise NamedPipeError(f"CloseHandle(pipe) failed (winerror={self.ctypes.get_last_error()})")


class PipeHandleState(Enum):
    # G-08: DISCONNECT_FAILED/CLOSE_FAILED were dead states (never entered);
    # failure detail lives in PipeHandleOwner.quarantine_reason instead.
    OPEN = "OPEN"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"
    QUARANTINED = "QUARANTINED"


class _IoLease:
    def __init__(self, owner, cancel_event):
        self._owner = owner
        self.cancel_event = cancel_event
        self._released = False
        self._lock = threading.Lock()
    def __enter__(self):
        return self
    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False
    def release(self):
        with self._lock:
            if self._released:
                return
            self._released = True
        self._owner._release_io()


class PipeHandleOwner:
    """Single native handle owner; close drains all operation leases first.

    Close-timeout semantics (G-08): state stays CLOSING with cancellation
    latched, so new I/O is permanently refused; the only continuation is
    retrying close() until drain confirms -- service never resumes.
    QUARANTINED is terminal for ordinary close(); the sole maintenance exit
    is maintenance_retry_close() with an audit record id, and only when the
    native CloseHandle was never attempted (disconnect/bundle failures).
    A failed CloseHandle is never retried: its outcome is unknown and the
    handle value may already have been reused.
    """
    OPEN = PipeHandleState.OPEN
    CLOSING = PipeHandleState.CLOSING
    CLOSED = PipeHandleState.CLOSED
    QUARANTINED = PipeHandleState.QUARANTINED

    def __init__(self, handle: int, api=None, *, disconnect=None, close_handle=None,
                 disconnect_required=True, clock=time.monotonic):
        if type(handle) is not int or handle <= 0:
            raise NamedPipeError("invalid owned Pipe handle")
        if api is not None:
            disconnect = disconnect or getattr(api, "disconnect", None)
            close_handle = close_handle or getattr(api, "close", None)
        if not callable(close_handle) or (disconnect_required and not callable(disconnect)):
            raise NamedPipeError("Pipe handle teardown callbacks are required")
        self._handle = handle
        self._disconnect = disconnect
        self._close = close_handle
        self._disconnect_required = bool(disconnect_required)
        self._clock = clock
        self._condition = threading.Condition()
        self._close_lock = threading.Lock()
        self._state = PipeHandleState.OPEN
        self._active = 0
        self._cancel = threading.Event()
        self._disconnect_done = not self._disconnect_required
        self._resource_bundle = None
        self._quarantine_reason = None

    def bind_resource_bundle(self, bundle):
        """Bind the connection's OVERLAPPED retention ledger to this native owner.

        The owner remains the only DisconnectNamedPipe/CloseHandle authority;
        the bundle contributes a second quiescence condition for kernel-owned
        operations that may outlive a timed-out/cancelled connect call.
        """
        if getattr(bundle, "pipe_handle", None) != self._handle:
            raise NamedPipeError("Pipe resource bundle handle does not match owner")
        acquisition = getattr(bundle, "acquisition", None)
        if (not callable(getattr(bundle, "request_close", None))
                or not callable(getattr(bundle, "is_quiescent", None))
                or not callable(getattr(bundle, "mark_closed", None))
                or not callable(getattr(acquisition, "transfer", None))
                or not callable(getattr(acquisition, "release", None))):
            raise NamedPipeError("Pipe resource bundle lacks lifecycle/ownership operations")
        with self._condition:
            if self._state is not PipeHandleState.OPEN or self._active:
                raise NamedPipeError("resource bundle must be bound before Pipe operations start")
            if self._resource_bundle is not None and self._resource_bundle is not bundle:
                raise NamedPipeError("a different Pipe resource bundle is already bound")
            if self._resource_bundle is bundle:
                return
            if not bundle.is_quiescent():
                raise NamedPipeError("resource bundle must be quiescent before ownership transfer")
            current_owner = acquisition.owner
            # Retain the bundle before crossing the transfer boundary. If the
            # token implementation raises after committing, this owner must
            # quarantine the native handle rather than close without its ledger.
            self._resource_bundle = bundle
            try:
                acquisition.transfer(current_owner, "pipe-handle-owner")
            except BaseException as exc:
                self._state = PipeHandleState.QUARANTINED
                self._quarantine_reason = "bundle_transfer_failed"
                self._condition.notify_all()
                raise NamedPipeError("Pipe resource acquisition transfer failed; owner quarantined") from exc

    @property
    def quarantine_reason(self):
        """Why the owner quarantined (None unless QUARANTINED); G-08."""
        with self._condition:
            return self._quarantine_reason

    def _quarantine(self, reason):
        with self._condition:
            self._state = PipeHandleState.QUARANTINED
            self._quarantine_reason = reason
            self._condition.notify_all()

    @property
    def handle(self):
        return self._handle
    @property
    def state(self):
        with self._condition:
            return self._state
    @property
    def active_operations(self):
        with self._condition:
            return self._active
    @property
    def cancellation_event(self):
        return self._cancel

    def acquire_io(self, cancel_event):
        if not callable(getattr(cancel_event, "is_set", None)):
            raise NamedPipeError("Pipe I/O cancellation event is invalid")
        with self._condition:
            if self._state is not PipeHandleState.OPEN:
                raise NamedPipeError("Pipe handle owner is not accepting new I/O")
            self._active += 1
            return _IoLease(self, cancel_event)

    def _release_io(self):
        with self._condition:
            if self._active <= 0:
                raise NamedPipeError("Pipe I/O lease underflow")
            self._active -= 1
            self._condition.notify_all()

    @contextmanager
    def operation(self, supplied_handle: int):
        if type(supplied_handle) is not int or supplied_handle != self._handle:
            raise NamedPipeError("Pipe handle does not match the owning handle")
        lease = self.acquire_io(threading.Event())
        try:
            yield self._handle
        finally:
            lease.release()

    def close(self, timeout_seconds: float = 5.0):
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or timeout_seconds <= 0):
            raise NamedPipeError("invalid Pipe handle shutdown timeout")
        with self._close_lock:
            self._close_once(float(timeout_seconds))

    def _close_once(self, timeout_seconds: float, *, maintenance_retry: bool = False):
        deadline = self._clock() + timeout_seconds
        with self._condition:
            if self._state is PipeHandleState.CLOSED:
                return
            if self._state is PipeHandleState.QUARANTINED:
                if not maintenance_retry:
                    raise NamedPipeError("Pipe handle is quarantined; teardown outcome is uncertain")
                self._state = PipeHandleState.CLOSING
                self._quarantine_reason = None
            if self._state is PipeHandleState.OPEN:
                self._state = PipeHandleState.CLOSING
            self._cancel.set()
            bundle = self._resource_bundle

        # Fence the bundle's own operation registry as well as this owner's
        # leases. This closes the gap where a cancelled OVERLAPPED operation is
        # retained after connect_server returns and its outer lease is released.
        if bundle is not None:
            try:
                bundle.request_close()
            except BaseException as exc:
                self._quarantine("bundle_fence_failed")
                raise NamedPipeError("Pipe operation ledger could not be fenced; handle quarantined") from exc

        with self._condition:
            while True:
                try:
                    bundle_quiet = bundle is None or bundle.is_quiescent()
                except BaseException as exc:
                    self._state = PipeHandleState.QUARANTINED
                    self._quarantine_reason = "bundle_state_unknown"
                    self._condition.notify_all()
                    raise NamedPipeError("Pipe operation ledger state is unknown; owner quarantined") from exc
                if not self._active and bundle_quiet:
                    break
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise NamedPipeError("timed out draining active Pipe operations; handle remains owned")
                self._condition.wait(min(remaining, 0.01))
            if self._state is not PipeHandleState.CLOSING:
                raise NamedPipeError("Pipe handle owner state does not permit close")

        if not self._disconnect_done:
            try:
                self._disconnect(self._handle)
            except BaseException as exc:
                self._quarantine("disconnect_failed")
                raise NamedPipeError("DisconnectNamedPipe failed; handle quarantined and not closed") from exc
            self._disconnect_done = True
        try:
            self._close(self._handle)
        except BaseException as exc:
            self._quarantine("close_failed")
            raise NamedPipeError("CloseHandle failed; handle quarantined and not retried") from exc
        # CloseHandle is an irreversible commit point. Retire the tracker only
        # after the native close is confirmed; if bookkeeping fails, retain the
        # CLOSED owner state so no caller can issue a second CloseHandle.
        tracker_error = None
        if bundle is not None:
            try:
                bundle.mark_closed()
                bundle.acquisition.release("pipe-handle-owner")
            except BaseException as exc:
                tracker_error = exc
        with self._condition:
            self._state = PipeHandleState.CLOSED
            self._condition.notify_all()
        if tracker_error is not None:
            raise NamedPipeError("native Pipe handle closed but resource ledger retirement failed") from tracker_error

    def shutdown(self, timeout_seconds: float = 5.0):
        return self.close(timeout_seconds)

    # Quarantine reasons where CloseHandle was never attempted and a
    # maintenance retry cannot double-close a reused handle value.
    _MAINTENANCE_RETRYABLE = frozenset(
        {"disconnect_failed", "bundle_fence_failed", "bundle_state_unknown"})

    def maintenance_retry_close(self, timeout_seconds: float = 5.0, *, audit_record_id: str):
        """G-08 maintenance exit from QUARANTINED, audit-gated.

        Only for failures before the native CloseHandle attempt. A failed
        CloseHandle (close_failed) or bundle transfer failure is never
        retried in-process; process exit remains the boundary.
        """
        if not isinstance(audit_record_id, str) or not audit_record_id.strip():
            raise NamedPipeError("maintenance retry requires a non-empty audit_record_id")
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or timeout_seconds <= 0):
            raise NamedPipeError("invalid Pipe handle shutdown timeout")
        with self._close_lock:
            with self._condition:
                if self._state is PipeHandleState.CLOSED:
                    return
                if self._state is not PipeHandleState.QUARANTINED:
                    raise NamedPipeError("maintenance retry is only for a quarantined Pipe handle owner")
                if self._quarantine_reason not in self._MAINTENANCE_RETRYABLE:
                    raise NamedPipeError(
                        f"quarantine reason {self._quarantine_reason!r} is not maintenance-retryable; "
                        "native close outcome is uncertain and must not be retried")
            self._close_once(float(timeout_seconds), maintenance_retry=True)


class OwnedPipeTransport:
    """Binds each transport operation to the owner's handle and cancellation fence."""
    def __init__(self, owner: PipeHandleOwner, transport):
        if not isinstance(owner, PipeHandleOwner):
            raise NamedPipeError("PipeHandleOwner is required")
        if (not callable(getattr(transport, "read_some", None))
                or not callable(getattr(transport, "write_some", None))):
            raise NamedPipeError("Pipe byte transport is incomplete")
        self._owner = owner
        self._transport = transport

    def _run(self, method, handle, *args):
        if type(handle) is not int or handle != self._owner.handle:
            raise NamedPipeError("supplied Pipe handle does not match owner")
        external = args[-1]
        lease = self._owner.acquire_io(external)
        class CombinedEvent:
            def is_set(inner):
                return external.is_set() or self._owner.cancellation_event.is_set()
        try:
            return method(self._owner.handle, *args[:-1], CombinedEvent())
        finally:
            lease.release()

    def read_some(self, handle, maximum, timeout_seconds, cancel_event):
        return self._run(self._transport.read_some, handle, maximum, timeout_seconds, cancel_event)
    def write_some(self, handle, data, timeout_seconds, cancel_event):
        return self._run(self._transport.write_some, handle, data, timeout_seconds, cancel_event)


class OwnedPipeConnection:
    """Connect-only view: connection completion is leased; teardown stays with owner."""
    def __init__(self, owner: PipeHandleOwner, connection):
        if not isinstance(owner, PipeHandleOwner):
            raise NamedPipeError("PipeHandleOwner is required")
        if not callable(getattr(connection, "connect_server", None)):
            raise NamedPipeError("Pipe connection lifecycle is incomplete")
        if getattr(connection, "pipe_handle", getattr(connection, "_handle", None)) != owner.handle:
            raise NamedPipeError("Pipe connection handle does not match owner")
        self._owner = owner
        self._connection = connection
        bundle = getattr(connection, "resource_bundle", None)
        if bundle is None:
            # G-09: without the OVERLAPPED retention ledger, pending kernel
            # operations are invisible to the owner and close could free
            # memory the kernel still references. Duck-typed connections
            # without a bundle are refused, not silently accepted.
            raise NamedPipeError(
                "Pipe connection must expose its resource_bundle ledger; "
                "bundle-less connections cannot be owned safely")
        owner.bind_resource_bundle(bundle)

    @property
    def state(self):
        return getattr(self._connection, "state", None)

    def connect_server(self, *, timeout_seconds=5.0, cancel_event=None):
        external = cancel_event if cancel_event is not None else threading.Event()
        lease = self._owner.acquire_io(external)
        class CombinedEvent:
            def is_set(inner):
                return external.is_set() or self._owner.cancellation_event.is_set()
        try:
            return self._connection.connect_server(
                timeout_seconds=timeout_seconds, cancel_event=CombinedEvent())
        finally:
            lease.release()
