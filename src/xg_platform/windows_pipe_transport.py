"""Cancelable Win32 OVERLAPPED Named Pipe transport.

Importing this module has no OS side effects. Constructing the Win32 API
adapter only binds functions; events are created per I/O operation.
"""
from __future__ import annotations
import os, threading, time
from typing import Protocol
from .windows_named_pipe import NamedPipeError
from .windows_resource_acquisition import PipeResourceBundle, OverlappedOperationBundle, ResourceQuarantineRegistry, PartialOperationRetention

ERROR_IO_PENDING = 997
ERROR_OPERATION_ABORTED = 995
ERROR_NOT_FOUND = 1168
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
INFINITE = 0xFFFFFFFF

class OverlappedApi(Protocol):
    def create_event(self) -> int: ...
    def start_read(self, pipe_handle: int, buffer, overlapped) -> tuple[bool, int]: ...
    def start_write(self, pipe_handle: int, buffer, overlapped) -> tuple[bool, int]: ...
    def wait_event(self, event_handle: int, timeout_ms: int) -> int: ...
    def get_result(self, pipe_handle: int, overlapped, wait: bool) -> tuple[bool, int, int]: ...
    def cancel(self, pipe_handle: int, overlapped) -> bool: ...
    def close_handle(self, handle: int) -> bool: ...

class Win32OverlappedTransport:
    """PipeChannel transport; all blocking is bounded and cancellation drains I/O."""
    def __init__(self, api: OverlappedApi | None = None, *, poll_seconds: float = 0.05, clock=time.monotonic,
                 quarantine_registry: ResourceQuarantineRegistry | None = None):
        if isinstance(poll_seconds,bool) or not isinstance(poll_seconds,(int,float)) or not 0.005 <= poll_seconds <= 0.25:
            raise NamedPipeError("invalid OVERLAPPED polling interval")
        if api is None:
            if os.name != "nt": raise NamedPipeError("OVERLAPPED Pipe I/O requires Windows")
            api = _CtypesOverlappedApi()
        self._api=api; self._poll=float(poll_seconds); self._clock=clock
        self._quarantine_registry = quarantine_registry or ResourceQuarantineRegistry()
        self._pipe_bundles: dict[int, PipeResourceBundle] = {}
        self._pipe_bundles_lock = threading.Lock()

    def read_some(self, pipe_handle: int, maximum: int, timeout_seconds: float, cancel_event: threading.Event) -> bytes:
        if isinstance(maximum,bool) or not isinstance(maximum,int) or maximum<=0: raise NamedPipeError("invalid read size")
        buf=bytearray(maximum)
        count=self._perform(pipe_handle,buf,False,timeout_seconds,cancel_event)
        if count<=0: return b""
        return bytes(buf[:count])

    def write_some(self, pipe_handle: int, data: memoryview, timeout_seconds: float, cancel_event: threading.Event) -> int:
        raw=bytes(data)
        if not raw: return 0
        buf=bytearray(raw)
        return self._perform(pipe_handle,buf,True,timeout_seconds,cancel_event)

    def _perform(self, pipe_handle, buffer, writing, timeout_seconds, cancel_event):
        if isinstance(timeout_seconds,bool) or not isinstance(timeout_seconds,(int,float)) or not 0 < timeout_seconds <= 30:
            raise NamedPipeError("invalid OVERLAPPED I/O timeout")
        # Validate and establish the parent Pipe ownership root before
        # acquiring an Event. No native handle may exist across a failure
        # while constructing or registering its parent bundle.
        if isinstance(pipe_handle, bool) or not isinstance(pipe_handle, int) or pipe_handle <= 0:
            raise NamedPipeError("invalid Pipe handle for OVERLAPPED I/O")
        with self._pipe_bundles_lock:
            pipe_bundle=self._pipe_bundles.get(pipe_handle)
            if pipe_bundle is None:
                pipe_bundle=PipeResourceBundle(pipe_handle, self._api)
                self._pipe_bundles[pipe_handle]=pipe_bundle
        partial=PartialOperationRetention(pipe_bundle, self._api, buffer, "write" if writing else "read")
        self._quarantine_registry.register_partial(partial)
        try:
            event=self._api.create_event()
        except BaseException:
            self._quarantine_registry.discard_partial(partial.retention_id)
            raise
        if not event:
            self._quarantine_registry.discard_partial(partial.retention_id)
            raise NamedPipeError("CreateEventW failed")
        partial.event_handle=event
        try:
            ov=self._api.new_overlapped(event) if hasattr(self._api,"new_overlapped") else {"event":event}
            partial.overlapped=ov
        except BaseException as exc:
            try:
                closed = self._api.close_handle(event)
            except Exception:
                closed = False
            if not closed:
                orphan=OverlappedOperationBundle(pipe_bundle,event,None,buffer,"write" if writing else "read")
                self._quarantine_registry.register(orphan)
                self._quarantine_registry.discard_partial(partial.retention_id)
                raise NamedPipeError("OVERLAPPED allocation failed; Event retained in quarantine") from exc
            self._quarantine_registry.discard_partial(partial.retention_id)
            raise
        try:
            operation_bundle=OverlappedOperationBundle(pipe_bundle,event,ov,buffer,"write" if writing else "read")
        except BaseException as exc:
            try:
                closed = self._api.close_handle(event) is True
            except BaseException:
                closed = False
            if closed:
                self._quarantine_registry.discard_partial(partial.retention_id)
                raise
            # The pre-registered record already strongly owns Pipe/API/Event/OVERLAPPED/buffer.
            raise NamedPipeError("OVERLAPPED bundle construction failed; partial resources retained for cleanup") from exc
        self._quarantine_registry.discard_partial(partial.retention_id)
        primary=None; count=0; pending=False; deadline=self._clock()+float(timeout_seconds)
        try:
            ok,n=self._api.start_write(pipe_handle,buffer,ov) if writing else self._api.start_read(pipe_handle,buffer,ov)
            if ok:
                count=n
            elif n != ERROR_IO_PENDING:
                raise NamedPipeError(f"OVERLAPPED I/O start failed (winerror={n})")
            else:
                pending=True
                operation_bundle.state="submitted"
                operation_bundle.kernel_submitted=True
                while True:
                    if cancel_event.is_set(): raise NamedPipeError("OVERLAPPED I/O cancelled")
                    remaining=deadline-self._clock()
                    if remaining<=0: raise NamedPipeError("OVERLAPPED I/O deadline exceeded")
                    wait_ms=max(1,min(int(self._poll*1000),int(remaining*1000)))
                    wait=self._api.wait_event(event,wait_ms)
                    if wait==WAIT_TIMEOUT: continue
                    if wait!=WAIT_OBJECT_0: raise NamedPipeError("OVERLAPPED event wait failed")
                    success,count,error=self._api.get_result(pipe_handle,ov,False)
                    if not success: raise NamedPipeError(f"OVERLAPPED completion failed (winerror={error})")
                    pending=False
                    operation_bundle.mark_terminal("completion_observed")
                    break
            if count<=0: raise NamedPipeError("OVERLAPPED I/O completed without progress")
            if count>len(buffer): raise NamedPipeError("OVERLAPPED I/O returned excessive byte count")
            return count
        except BaseException as exc:
            primary=exc
            raise
        finally:
            cleanup_error=None
            if pending:
                try:
                    operation_bundle.state="cancel_requested"
                    cancel_result=self._api.cancel(pipe_handle,ov)
                    if isinstance(cancel_result,tuple): cancel_ok,cancel_error=cancel_result
                    else: cancel_ok,cancel_error=bool(cancel_result),0
                    # A hard cancellation failure is not evidence that the
                    # kernel released the operation. ERROR_NOT_FOUND is the
                    # only failure treated as a completion race to query.
                    if not cancel_ok and cancel_error != ERROR_NOT_FOUND:
                        operation_bundle.last_error=cancel_error
                        self._quarantine_registry.register(operation_bundle)
                        event=0
                        cleanup_error=NamedPipeError("CancelIoEx failed; Event/OVERLAPPED/buffer retained")
                        raise cleanup_error
                    # CancelIoEx is only a request. Always query completion
                    # nonblocking; ERROR_NOT_FOUND is a race, not completion.
                    drain_deadline=self._clock()+1.0
                    drained=False
                    while True:
                        success,drained_count,error=self._api.get_result(pipe_handle,ov,False)
                        if success:
                            count=drained_count
                            operation_bundle.mark_terminal("drained")
                            drained=True
                            break
                        if error==ERROR_OPERATION_ABORTED:
                            operation_bundle.mark_terminal("drained",error)
                            drained=True
                            break
                        if error!=ERROR_IO_PENDING:
                            operation_bundle.last_error=error
                            break
                        if self._clock()>=drain_deadline:
                            operation_bundle.last_error=error
                            break
                        wait_ms=max(1,min(int(self._poll*1000),int(max(0.001,drain_deadline-self._clock())*1000)))
                        wait=self._api.wait_event(event,wait_ms)
                        if wait not in {WAIT_TIMEOUT,WAIT_OBJECT_0}:
                            operation_bundle.last_error=wait
                            break
                    if not drained:
                        self._quarantine_registry.register(operation_bundle)
                        event=0
                        reason=("CancelIoEx failed" if not cancel_ok and cancel_error!=ERROR_NOT_FOUND else "OVERLAPPED completion remained unconfirmed")
                        cleanup_error=NamedPipeError(f"{reason}; Event/OVERLAPPED/buffer retained")
                except Exception as exc:
                    operation_bundle.last_error=getattr(exc,"winerror",0) or 0
                    try: self._quarantine_registry.register(operation_bundle)
                    except Exception: pass
                    event=0
                    cleanup_error=NamedPipeError("OVERLAPPED cancellation cleanup failed; operation bundle retained")
                    cleanup_error.__cause__=exc
            try:
                if event and not self._api.close_handle(event):
                    self._quarantine_registry.register(operation_bundle)
                    operation_bundle.pipe.register_unresolved(operation_bundle)
                    close_error=NamedPipeError("OVERLAPPED event CloseHandle failed; operation bundle retained")
                    if cleanup_error is None: cleanup_error=close_error
                elif event and operation_bundle.state in {"completion_observed","drained","created"}:
                    operation_bundle.mark_event_closed()
                    if operation_bundle.acquisition and not operation_bundle.acquisition.released:
                        operation_bundle.acquisition.release(operation_bundle.acquisition.owner)
                    operation_bundle.pipe.release_operation(operation_bundle.operation_id)
                    self._quarantine_registry.discard_confirmed(operation_bundle.operation_id)
            except Exception as exc:
                if cleanup_error is None:
                    cleanup_error=NamedPipeError("OVERLAPPED event CloseHandle raised")
                    cleanup_error.__cause__=exc
            if cleanup_error is not None:
                if primary is not None: raise cleanup_error from primary
                raise cleanup_error

class _CtypesOverlappedApi:
    """Thin Win32 binding; no events or Pipe handles are created at import/init."""
    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes=ctypes; self.wintypes=wintypes
        k=ctypes.WinDLL("kernel32",use_last_error=True); self.k=k
        class OVERLAPPED(ctypes.Structure):
            _fields_=[("Internal",ctypes.c_size_t),("InternalHigh",ctypes.c_size_t),("Offset",wintypes.DWORD),("OffsetHigh",wintypes.DWORD),("hEvent",wintypes.HANDLE)]
        self.OVERLAPPED=OVERLAPPED
        k.CreateEventW.restype=wintypes.HANDLE; k.CreateEventW.argtypes=[ctypes.c_void_p,wintypes.BOOL,wintypes.BOOL,wintypes.LPCWSTR]
        k.ReadFile.restype=wintypes.BOOL; k.ReadFile.argtypes=[wintypes.HANDLE,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(wintypes.DWORD),ctypes.POINTER(OVERLAPPED)]
        k.WriteFile.restype=wintypes.BOOL; k.WriteFile.argtypes=[wintypes.HANDLE,ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(wintypes.DWORD),ctypes.POINTER(OVERLAPPED)]
        k.WaitForSingleObject.restype=wintypes.DWORD; k.WaitForSingleObject.argtypes=[wintypes.HANDLE,wintypes.DWORD]
        k.GetOverlappedResult.restype=wintypes.BOOL; k.GetOverlappedResult.argtypes=[wintypes.HANDLE,ctypes.POINTER(OVERLAPPED),ctypes.POINTER(wintypes.DWORD),wintypes.BOOL]
        k.CancelIoEx.restype=wintypes.BOOL; k.CancelIoEx.argtypes=[wintypes.HANDLE,ctypes.POINTER(OVERLAPPED)]
        k.CloseHandle.restype=wintypes.BOOL; k.CloseHandle.argtypes=[wintypes.HANDLE]
    def create_event(self): return int(self.k.CreateEventW(None,True,False,None) or 0)
    def new_overlapped(self,event):
        ov=self.OVERLAPPED(); ov.hEvent=event; return ov
    def start_read(self,handle,buffer,ov):
        c=self.ctypes; w=self.wintypes; raw=(c.c_ubyte*len(buffer)).from_buffer(buffer); ov._buffer=raw; n=w.DWORD()
        ok=bool(self.k.ReadFile(handle,raw,len(buffer),c.byref(n),c.byref(ov)))
        return ok,(int(n.value) if ok else int(c.get_last_error()))
    def start_write(self,handle,buffer,ov):
        c=self.ctypes; w=self.wintypes; raw=(c.c_ubyte*len(buffer)).from_buffer(buffer); ov._buffer=raw; n=w.DWORD()
        ok=bool(self.k.WriteFile(handle,raw,len(buffer),c.byref(n),c.byref(ov)))
        return ok,(int(n.value) if ok else int(c.get_last_error()))
    def wait_event(self,event,timeout_ms): return int(self.k.WaitForSingleObject(event,timeout_ms))
    def get_result(self,handle,ov,wait):
        n=self.wintypes.DWORD(); ok=bool(self.k.GetOverlappedResult(handle,self.ctypes.byref(ov),self.ctypes.byref(n),bool(wait)))
        return ok,int(n.value),int(self.ctypes.get_last_error() if not ok else 0)
    def cancel(self,handle,ov):
        ok=bool(self.k.CancelIoEx(handle,self.ctypes.byref(ov)))
        return ok,(0 if ok else int(self.ctypes.get_last_error()))
    def close_handle(self,handle): return bool(self.k.CloseHandle(handle))
