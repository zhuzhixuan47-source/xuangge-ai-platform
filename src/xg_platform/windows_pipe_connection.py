"""Bounded ConnectNamedPipe lifecycle for the Gateway server side.

Importing this module has no OS side effects. Real Win32 calls occur only when
an explicit connection method is invoked; tests inject a fake API.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Protocol

from .windows_named_pipe import NamedPipeError
from .windows_resource_acquisition import PipeResourceBundle, OverlappedOperationBundle, ResourceQuarantineRegistry, PartialOperationRetention
from .windows_pipe_transport import (
    ERROR_IO_PENDING, ERROR_NOT_FOUND, ERROR_OPERATION_ABORTED,
    WAIT_OBJECT_0, WAIT_TIMEOUT,
)

ERROR_PIPE_CONNECTED = 535


class PipeConnectionApi(Protocol):
    def create_event(self) -> int: ...
    def new_overlapped(self, event_handle: int): ...
    def start_connect(self, pipe_handle: int, overlapped) -> tuple[bool, int]: ...
    def wait_event(self, event_handle: int, timeout_ms: int) -> int: ...
    def get_result(self, pipe_handle: int, overlapped, wait: bool) -> tuple[bool, int, int]: ...
    def cancel(self, pipe_handle: int, overlapped) -> tuple[bool, int]: ...
    def disconnect_pipe(self, pipe_handle: int) -> tuple[bool, int]: ...
    def close_handle(self, handle: int) -> bool: ...


class Win32PipeConnection:
    """Single-instance server pipe lifecycle with bounded connect/cancel."""

    def __init__(self, pipe_handle: int, api: PipeConnectionApi | None = None,
                 *, poll_seconds: float = 0.05, clock=time.monotonic,
                 pipe_bundle: PipeResourceBundle | None = None,
                 quarantine_registry: ResourceQuarantineRegistry | None = None):
        if isinstance(pipe_handle, bool) or not isinstance(pipe_handle, int) or pipe_handle <= 0:
            raise NamedPipeError("invalid server Pipe handle")
        if isinstance(poll_seconds, bool) or not isinstance(poll_seconds, (int, float)) or not 0.005 <= poll_seconds <= 0.25:
            raise NamedPipeError("invalid Pipe connection polling interval")
        if api is None:
            if os.name != "nt":
                raise NamedPipeError("Pipe connection requires Windows")
            api = _CtypesPipeConnectionApi()
        self._handle = pipe_handle
        self._api = api
        self._poll = float(poll_seconds)
        self._clock = clock
        self._state = "created"
        self._lock = threading.Lock()
        self._pipe_bundle = pipe_bundle or PipeResourceBundle(pipe_handle, self._api)
        self._quarantine_registry = quarantine_registry or ResourceQuarantineRegistry()
        if self._pipe_bundle.pipe_handle != pipe_handle:
            raise NamedPipeError("Pipe resource bundle handle mismatch")

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def resource_bundle(self):
        """Expose the operation-retention ledger for binding to PipeHandleOwner."""
        return self._pipe_bundle

    def connect_server(self, *, timeout_seconds: float = 5.0,
                       cancel_event: threading.Event | None = None) -> None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not 0.05 <= timeout_seconds <= 30:
            raise NamedPipeError("Pipe connect timeout must be between 0.05 and 30 seconds")
        cancel = cancel_event if cancel_event is not None else threading.Event()
        with self._lock:
            if self._state not in {"created", "disconnected"}:
                raise NamedPipeError("Pipe server is not in a connectable state")
            self._state = "connecting"

        partial = PartialOperationRetention(self._pipe_bundle, self._api, None, "connect")
        try:
            self._quarantine_registry.register_partial(partial)
        except BaseException:
            # A concurrent close fence may reject registration before any
            # native Event exists. Restore a closable state rather than leave
            # the connection permanently stuck in "connecting".
            with self._lock:
                self._state = "failed"
            raise
        try:
            event = self._api.create_event()
        except BaseException:
            self._quarantine_registry.discard_partial(partial.retention_id)
            with self._lock:
                self._state = "failed"
            raise
        if not event:
            self._quarantine_registry.discard_partial(partial.retention_id)
            with self._lock:
                self._state = "failed"
            raise NamedPipeError("ConnectNamedPipe event creation failed")
        partial.event_handle = event
        try:
            overlapped = self._api.new_overlapped(event)
            partial.overlapped = overlapped
        except BaseException as exc:
            try:
                closed = self._api.close_handle(event)
            except Exception:
                closed = False
            if not closed:
                orphan = OverlappedOperationBundle(self._pipe_bundle, event, None, None, "connect")
                self._quarantine_registry.register(orphan)
                self._quarantine_registry.discard_partial(partial.retention_id)
                raise NamedPipeError("ConnectNamedPipe OVERLAPPED allocation failed; Event retained in quarantine") from exc
            self._quarantine_registry.discard_partial(partial.retention_id)
            raise
        try:
            operation_bundle = OverlappedOperationBundle(self._pipe_bundle, event, overlapped, None, "connect")
        except BaseException as exc:
            try:
                closed = self._api.close_handle(event) is True
            except BaseException:
                closed = False
            if closed:
                self._quarantine_registry.discard_partial(partial.retention_id)
                with self._lock:
                    self._state = "failed"
                raise
            with self._lock:
                self._state = "failed"
            raise NamedPipeError("ConnectNamedPipe bundle construction failed; partial resources retained for cleanup") from exc
        self._quarantine_registry.discard_partial(partial.retention_id)
        pending = False
        primary = None
        established_during_cancel = False
        deadline = self._clock() + float(timeout_seconds)
        try:
            ok, error = self._api.start_connect(self._handle, overlapped)
            if ok or error == ERROR_PIPE_CONNECTED:
                with self._lock:
                    self._state = "connected"
                return
            if error != ERROR_IO_PENDING:
                raise NamedPipeError(f"ConnectNamedPipe failed (winerror={error})")
            pending = True
            operation_bundle.state = "submitted"
            operation_bundle.kernel_submitted = True
            while True:
                if cancel.is_set():
                    raise NamedPipeError("Pipe connection cancelled")
                remaining = deadline - self._clock()
                if remaining <= 0:
                    raise NamedPipeError("Pipe connection deadline exceeded")
                wait_ms = max(1, min(int(self._poll * 1000), int(remaining * 1000)))
                wait = self._api.wait_event(event, wait_ms)
                if wait == WAIT_TIMEOUT:
                    continue
                if wait != WAIT_OBJECT_0:
                    raise NamedPipeError("ConnectNamedPipe event wait failed")
                success, _, result_error = self._api.get_result(self._handle, overlapped, False)
                if not success:
                    raise NamedPipeError(f"ConnectNamedPipe completion failed (winerror={result_error})")
                pending = False
                operation_bundle.mark_terminal("completion_observed")
                with self._lock:
                    self._state = "connected"
                return
        except BaseException as exc:
            primary = exc
            with self._lock:
                self._state = "failed"
            raise
        finally:
            cleanup_error = None
            if pending:
                try:
                    cancel_ok, cancel_error = self._api.cancel(self._handle, overlapped)
                    if not cancel_ok and cancel_error != ERROR_NOT_FOUND:
                        cleanup_error = NamedPipeError(
                            f"ConnectNamedPipe cancellation unconfirmed; Pipe/event/OVERLAPPED retained (winerror={cancel_error})"
                        )
                        self._quarantine_registry.register(operation_bundle)
                        event = 0
                    elif not cancel_ok:
                        # ERROR_NOT_FOUND means completion may have won the race;
                        # query nonblocking and retain everything if still pending.
                        success, _, result_error = self._api.get_result(self._handle, overlapped, False)
                        if success:
                            operation_bundle.mark_terminal("drained")
                            with self._lock:
                                self._state = "connected"
                            established_during_cancel = True
                        elif result_error == ERROR_OPERATION_ABORTED:
                            operation_bundle.mark_terminal("drained", result_error)
                        elif result_error == ERROR_IO_PENDING:
                            cleanup_error = NamedPipeError(
                                "ConnectNamedPipe completion race left I/O pending; Pipe/event/OVERLAPPED retained"
                            )
                            self._quarantine_registry.register(operation_bundle)
                            event = 0
                        else:
                            operation_bundle.last_error = result_error
                            cleanup_error = NamedPipeError(
                                f"ConnectNamedPipe completion query failed (winerror={result_error}); operation retained"
                            )
                            self._quarantine_registry.register(operation_bundle)
                            event = 0
                    else:
                        # CancelIoEx only requests cancellation. Drain with a
                        # separate bounded deadline; never use wait=True.
                        drain_deadline = self._clock() + 1.0
                        drained = False
                        while self._clock() < drain_deadline:
                            remaining = drain_deadline - self._clock()
                            wait = self._api.wait_event(event, max(1, min(int(self._poll * 1000), int(remaining * 1000))))
                            if wait == WAIT_TIMEOUT:
                                continue
                            if wait != WAIT_OBJECT_0:
                                cleanup_error = NamedPipeError("ConnectNamedPipe cancellation drain wait failed")
                                break
                            success, _, result_error = self._api.get_result(self._handle, overlapped, False)
                            if success:
                                operation_bundle.mark_terminal("drained")
                                with self._lock:
                                    self._state = "connected"
                                established_during_cancel = True
                                drained = True
                                break
                            if result_error == ERROR_IO_PENDING:
                                continue
                            if result_error == ERROR_OPERATION_ABORTED:
                                operation_bundle.mark_terminal("drained", result_error)
                                drained = True
                                break
                            cleanup_error = NamedPipeError(
                                f"ConnectNamedPipe cancellation drain failed (winerror={result_error})"
                            )
                            # A non-pending completion error is terminal: the
                            # kernel no longer owns this OVERLAPPED structure.
                            operation_bundle.mark_terminal("drained", result_error)
                            drained = True
                            break
                        if not drained:
                            cleanup_error = NamedPipeError(
                                "ConnectNamedPipe cancellation drain deadline exceeded; Pipe/event/OVERLAPPED retained"
                            )
                            self._quarantine_registry.register(operation_bundle)
                            event = 0
                except Exception as exc:
                    cleanup_error = NamedPipeError("ConnectNamedPipe cancellation cleanup failed; Pipe/event/OVERLAPPED retained")
                    self._quarantine_registry.register(operation_bundle)
                    event = 0
                    cleanup_error.__cause__ = exc
            try:
                if event and not self._api.close_handle(event):
                    self._quarantine_registry.register(operation_bundle)
                    self._pipe_bundle.register_unresolved(operation_bundle)
                    close_error = NamedPipeError("Pipe connection event CloseHandle failed; operation bundle retained")
                    if cleanup_error is None:
                        cleanup_error = close_error
                elif event and operation_bundle.state in {"completion_observed", "drained", "created"}:
                    operation_bundle.mark_event_closed()
                    if operation_bundle.acquisition and not operation_bundle.acquisition.released:
                        operation_bundle.acquisition.release(operation_bundle.acquisition.owner)
                    self._pipe_bundle.release_operation(operation_bundle.operation_id)
                    self._quarantine_registry.discard_confirmed(operation_bundle.operation_id)
            except Exception as exc:
                if cleanup_error is None:
                    cleanup_error = NamedPipeError("Pipe connection event CloseHandle raised")
                    cleanup_error.__cause__ = exc
            if cleanup_error is not None:
                with self._lock:
                    self._state = "failed"
                if primary is not None:
                    raise cleanup_error from primary
                raise cleanup_error
            if established_during_cancel and primary is not None:
                # G-11 semantics: cancellation lost the race and the pipe IS
                # connected (state == "connected"); the caller still sees
                # its cancellation/deadline error, but the message and state
                # agree that a live connection exists and must be torn down
                # by the owner, not assumed absent.
                raise NamedPipeError(
                    f"{primary}; connection was established during cancel drain "
                    "and remains connected until owner teardown") from primary

    def _assert_close_authority(self) -> None:
        # G-09: once the bundle acquisition transferred to PipeHandleOwner,
        # the owner is the sole Disconnect/Close authority; the raw
        # connection must not act as a second close authority.
        token = self._pipe_bundle.acquisition
        # "adapter" is the Gateway adapter's own coordinated authority
        # (it drives this connection's close); only the PipeHandleOwner
        # transfer makes the raw connection a forbidden second authority.
        if token is not None and not token.released and token.owner == "pipe-handle-owner":
            raise NamedPipeError(
                "Pipe handle teardown is owned by PipeHandleOwner; "
                "raw connection disconnect/close is refused")

    def disconnect_server(self) -> None:
        self._assert_close_authority()
        with self._lock:
            if self._state != "connected":
                raise NamedPipeError("only a connected server Pipe can be disconnected")
            ok, error = self._api.disconnect_pipe(self._handle)
            if not ok:
                self._state = "failed"
                raise NamedPipeError(f"DisconnectNamedPipe failed (winerror={error})")
            self._state = "disconnected"

    def close_server_handle(self) -> None:
        self._assert_close_authority()
        with self._lock:
            if self._state == "connecting":
                raise NamedPipeError("cannot close Pipe handle while connection is pending")
            if self._state == "connected":
                raise NamedPipeError("disconnect server Pipe before closing its handle")
            if self._state == "closed":
                # Native CloseHandle is a one-way commit point. A previous
                # call may have closed the handle but failed while retiring a
                # connection-owned acquisition token; retry only that ledger
                # retirement and never call CloseHandle a second time.
                token = self._pipe_bundle.acquisition
                if token is not None and not token.released and token.owner == "connection":
                    token.release("connection")
                return
            if not self._pipe_bundle.request_close() or self._quarantine_registry.for_pipe(self._handle):
                raise NamedPipeError("cannot close Pipe handle while kernel connection state is unresolved")
            if not self._pipe_bundle.begin_native_close():
                if self._pipe_bundle.state == "closed":
                    self._state = "closed"
                    token = self._pipe_bundle.acquisition
                    if token is not None and not token.released and token.owner == "connection":
                        token.release("connection")
                    return
                raise NamedPipeError("another owner is closing the Pipe handle")
            try:
                closed = self._api.close_handle(self._handle) is True
            except BaseException:
                # The native side effect may already have happened. Never make
                # this HANDLE eligible for another CloseHandle attempt.
                self._pipe_bundle.mark_native_close_unknown()
                self._state = "close_outcome_unknown"
                raise
            self._pipe_bundle.finish_native_close(closed)
            if not closed:
                self._state = "failed"
                raise NamedPipeError("server Pipe handle CloseHandle failed")
            # Record native closure before retiring the token. If token
            # retirement fails, a later call can safely retry the token only.
            self._state = "closed"
            token = self._pipe_bundle.acquisition
            if token is not None and not token.released and token.owner == "connection":
                token.release("connection")


class _CtypesPipeConnectionApi:
    """Explicit Win32 ConnectNamedPipe adapter; no handles created on import."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        self.wintypes = wintypes
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_size_t),
                ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        self.OVERLAPPED = OVERLAPPED
        k = self.kernel32
        k.CreateEventW.restype = wintypes.HANDLE
        k.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k.ConnectNamedPipe.restype = wintypes.BOOL
        k.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.GetOverlappedResult.restype = wintypes.BOOL
        k.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED), ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
        k.CancelIoEx.restype = wintypes.BOOL
        k.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
        k.DisconnectNamedPipe.restype = wintypes.BOOL
        k.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]

    def create_event(self):
        return int(self.kernel32.CreateEventW(None, True, False, None) or 0)

    def new_overlapped(self, event):
        ov = self.OVERLAPPED()
        ov.hEvent = event
        return ov

    def start_connect(self, pipe_handle, overlapped):
        ok = bool(self.kernel32.ConnectNamedPipe(pipe_handle, self.ctypes.byref(overlapped)))
        return ok, (0 if ok else int(self.ctypes.get_last_error()))

    def wait_event(self, event_handle, timeout_ms):
        return int(self.kernel32.WaitForSingleObject(event_handle, timeout_ms))

    def get_result(self, pipe_handle, overlapped, wait):
        count = self.wintypes.DWORD()
        ok = bool(self.kernel32.GetOverlappedResult(
            pipe_handle, self.ctypes.byref(overlapped), self.ctypes.byref(count), bool(wait)
        ))
        return ok, int(count.value), (0 if ok else int(self.ctypes.get_last_error()))

    def cancel(self, pipe_handle, overlapped):
        ok = bool(self.kernel32.CancelIoEx(pipe_handle, self.ctypes.byref(overlapped)))
        return ok, (0 if ok else int(self.ctypes.get_last_error()))

    def disconnect_pipe(self, pipe_handle):
        ok = bool(self.kernel32.DisconnectNamedPipe(pipe_handle))
        return ok, (0 if ok else int(self.ctypes.get_last_error()))

    def close_handle(self, handle):
        return bool(self.kernel32.CloseHandle(handle))
