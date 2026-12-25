"""LEGACY standalone overlapped Named Pipe prototype; not used by production Gateway composition.

This module does not create pipe instances, authenticate peers, or close pipe
handles. It provides overlapped ConnectNamedPipe acceptance plus byte transport
for caller-created handles. The caller owns each handle and MUST drain accept
and channel I/O before teardown. Each operation owns its OVERLAPPED, event and
buffer until completion has been observed, including after CancelIoEx.

G-10 guardrails: cancel drain is bounded (never INFINITE); the quarantine
retention list is capped and observable; constructing transport/acceptor
without a PipeHandleOwner requires the explicit unsafe_without_owner=True
opt-in, because without an owner lease the caller can close the handle
while kernel I/O is in flight.
"""
from __future__ import annotations
import os
import threading
import time
from contextlib import nullcontext
from typing import Protocol
from .windows_named_pipe import NamedPipeError

ERROR_IO_PENDING = 997
ERROR_OPERATION_ABORTED = 995
ERROR_NOT_FOUND = 1168
ERROR_PIPE_CONNECTED = 535
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
WAIT_FAILED = 0xFFFFFFFF
INFINITE = 0xFFFFFFFF

class _OperationApi(Protocol):
    def begin_read(self, handle: int, maximum: int): ...
    def begin_write(self, handle: int, data: bytes): ...
    def wait(self, operation, milliseconds: int) -> int: ...
    def cancel(self, handle: int, operation) -> tuple[bool, int]: ...
    def result(self, handle: int, operation) -> tuple[bool, int, int]: ...
    def drain_after_cancel(self, handle: int, operation) -> None: ...
    def close_operation(self, operation) -> None: ...

class Win32OverlappedApi:
    """Thin ctypes wrapper; construction is Windows-only and performs no I/O."""
    def __init__(self):
        if os.name != "nt":
            raise NamedPipeError("overlapped Named Pipe transport requires Windows")
        import ctypes
        from ctypes import wintypes
        self.ctypes=ctypes; self.wintypes=wintypes
        self.k=ctypes.WinDLL("kernel32",use_last_error=True)
        self._quarantine=[]
        self._quarantine_overflow=0
        ULONG_PTR = ctypes.c_size_t
        class OVERLAPPED(ctypes.Structure):
            _fields_=[("Internal",ULONG_PTR),("InternalHigh",ULONG_PTR),("Offset",wintypes.DWORD),("OffsetHigh",wintypes.DWORD),("hEvent",wintypes.HANDLE)]
        self.OVERLAPPED=OVERLAPPED
        self.k.CreateEventW.restype=wintypes.HANDLE
        self.k.CreateEventW.argtypes=[wintypes.LPVOID,wintypes.BOOL,wintypes.BOOL,wintypes.LPCWSTR]
        self.k.ConnectNamedPipe.restype=wintypes.BOOL
        self.k.ConnectNamedPipe.argtypes=[wintypes.HANDLE,ctypes.POINTER(OVERLAPPED)]
        self.k.ReadFile.restype=wintypes.BOOL
        self.k.ReadFile.argtypes=[wintypes.HANDLE,wintypes.LPVOID,wintypes.DWORD,ctypes.POINTER(wintypes.DWORD),ctypes.POINTER(OVERLAPPED)]
        self.k.WriteFile.restype=wintypes.BOOL
        self.k.WriteFile.argtypes=[wintypes.HANDLE,wintypes.LPCVOID,wintypes.DWORD,ctypes.POINTER(wintypes.DWORD),ctypes.POINTER(OVERLAPPED)]
        self.k.WaitForSingleObject.restype=wintypes.DWORD
        self.k.WaitForSingleObject.argtypes=[wintypes.HANDLE,wintypes.DWORD]
        self.k.CancelIoEx.restype=wintypes.BOOL
        self.k.CancelIoEx.argtypes=[wintypes.HANDLE,ctypes.POINTER(OVERLAPPED)]
        self.k.GetOverlappedResult.restype=wintypes.BOOL
        self.k.GetOverlappedResult.argtypes=[wintypes.HANDLE,ctypes.POINTER(OVERLAPPED),ctypes.POINTER(wintypes.DWORD),wintypes.BOOL]
        self.k.CloseHandle.restype=wintypes.BOOL
        self.k.CloseHandle.argtypes=[wintypes.HANDLE]
    def _new(self, handle, payload, is_read):
        event=self.k.CreateEventW(None,True,False,None)
        if not event: raise NamedPipeError(f"CreateEventW failed (winerror={self.ctypes.get_last_error()})")
        ov=self.OVERLAPPED(); ov.hEvent=event
        if is_read:
            buffer=self.ctypes.create_string_buffer(payload)
            count=self.wintypes.DWORD(0)
            ok=self.k.ReadFile(handle,buffer,len(buffer),self.ctypes.byref(count),self.ctypes.byref(ov))
        else:
            raw=bytes(payload); buffer=self.ctypes.create_string_buffer(raw,len(raw))
            count=self.wintypes.DWORD(0)
            ok=self.k.WriteFile(handle,buffer,len(raw),self.ctypes.byref(count),self.ctypes.byref(ov))
        error=0 if ok else self.ctypes.get_last_error()
        pending=(not ok and error==ERROR_IO_PENDING)
        return {"event":event,"ov":ov,"buffer":buffer,"count":int(count.value),"pending":pending,"error":error,"immediate":bool(ok),"safe_to_close":bool(ok or not pending)}
    def begin_connect(self,handle):
        event=self.k.CreateEventW(None,True,False,None)
        if not event: raise NamedPipeError(f"CreateEventW failed (winerror={self.ctypes.get_last_error()})")
        ov=self.OVERLAPPED(); ov.hEvent=event
        ok=bool(self.k.ConnectNamedPipe(handle,self.ctypes.byref(ov)))
        error=0 if ok else self.ctypes.get_last_error()
        already_connected=(not ok and error==ERROR_PIPE_CONNECTED)
        pending=(not ok and error==ERROR_IO_PENDING)
        return {"event":event,"ov":ov,"buffer":None,"count":0,"pending":pending,"error":error,"immediate":bool(ok or already_connected),"safe_to_close":bool(ok or already_connected or not pending)}
    def begin_read(self,handle,maximum):
        return self._new(handle,maximum,True)
    def begin_write(self,handle,data):
        return self._new(handle,data,False)
    def wait(self,operation,milliseconds):
        return int(self.k.WaitForSingleObject(operation["event"],milliseconds))
    def cancel(self,handle,operation):
        ok=bool(self.k.CancelIoEx(handle,self.ctypes.byref(operation["ov"])))
        return ok,0 if ok else self.ctypes.get_last_error()
    def result(self,handle,operation):
        count=self.wintypes.DWORD(0)
        ok=bool(self.k.GetOverlappedResult(handle,self.ctypes.byref(operation["ov"]),self.ctypes.byref(count),False))
        # GetOverlappedResult is called only after the event is signaled; either
        # success or a terminal I/O error means the kernel no longer owns buffers.
        operation["safe_to_close"]=True
        return ok,int(count.value),0 if ok else self.ctypes.get_last_error()
    QUARANTINE_CAP=64
    @property
    def quarantined_operations(self):
        return len(self._quarantine)
    @property
    def quarantine_overflow(self):
        return self._quarantine_overflow
    def _retain_quarantined(self,operation):
        # Bounded retention (G-10): beyond the cap we still must not free
        # kernel-referenced memory, so count the overflow observably and
        # retain; the cap is a maintenance alarm, not a free-list.
        if len(self._quarantine)>=self.QUARANTINE_CAP:
            self._quarantine_overflow+=1
        self._quarantine.append(operation)
    def drain_after_cancel(self,handle,operation,timeout_seconds=5.0):
        # Never free OVERLAPPED/buffer memory while the kernel may still
        # reference it, but never wait INFINITE either (G-10): bounded
        # slices, then quarantine the operation and raise.
        if isinstance(timeout_seconds,bool) or not isinstance(timeout_seconds,(int,float)) or timeout_seconds<=0:
            raise NamedPipeError("overlapped cancel drain timeout must be positive")
        deadline=time.monotonic()+float(timeout_seconds)
        while True:
            remaining=deadline-time.monotonic()
            if remaining<=0:
                operation["safe_to_close"]=False
                raise NamedPipeError("timed out draining cancelled OVERLAPPED operation; operation quarantined")
            result=self.wait(operation,max(1,int(min(remaining,0.25)*1000)))
            if result==WAIT_OBJECT_0:
                break
            if result!=WAIT_TIMEOUT:
                operation["safe_to_close"]=False
                raise NamedPipeError(f"failed to drain cancelled OVERLAPPED operation (wait={result}); operation quarantined")
        self.result(handle,operation)
        operation["safe_to_close"]=True
    def close_operation(self,operation):
        if not operation.get("safe_to_close",False):
            self._retain_quarantined(operation)
            raise NamedPipeError("OVERLAPPED operation completion is unknown; event and buffer quarantined")
        if operation["event"] and not self.k.CloseHandle(operation["event"]):
            self._retain_quarantined(operation)
            raise NamedPipeError(f"CloseHandle(event) failed (winerror={self.ctypes.get_last_error()}); operation quarantined")

class Win32OverlappedPipeTransport:
    """Legacy standalone prototype. Production uses windows_pipe_transport.Win32OverlappedTransport."""
    def __init__(self, *, api: _OperationApi | None = None, owner=None, clock=time.monotonic, poll_interval=0.05, unsafe_without_owner=False, drain_timeout_seconds=5.0):
        if owner is None and unsafe_without_owner is not True:
            raise NamedPipeError("legacy overlapped transport requires a PipeHandleOwner or explicit unsafe_without_owner=True")
        if isinstance(drain_timeout_seconds,bool) or not isinstance(drain_timeout_seconds,(int,float)) or drain_timeout_seconds<=0:
            raise NamedPipeError("overlapped cancel drain timeout must be positive")
        self._drain_timeout=float(drain_timeout_seconds)
        self._api=api if api is not None else Win32OverlappedApi()
        self._owner=owner
        self._clock=clock
        if isinstance(poll_interval,bool) or not isinstance(poll_interval,(int,float)) or not 0.001<=poll_interval<=0.25:
            raise NamedPipeError("overlapped poll interval is invalid")
        self._poll=float(poll_interval)

    def _drain(self,handle,op):
        try:
            self._api.drain_after_cancel(handle,op,timeout_seconds=self._drain_timeout)
        except TypeError:
            self._api.drain_after_cancel(handle,op)
    def _finish(self,handle,op,timeout,cancel_event):
        if not op["immediate"] and not op["pending"]:
            raise NamedPipeError(f"overlapped I/O initiation failed (winerror={op['error']})")
        if op["immediate"]:
            return op["count"]
        deadline=self._clock()+timeout
        while True:
            owner_cancelled=bool(self._owner is not None and self._owner.cancellation_event.is_set())
            if cancel_event.is_set() or owner_cancelled or self._clock()>=deadline:
                cancelled=cancel_event.is_set() or owner_cancelled
                self._api.cancel(handle,op)
                self._drain(handle,op)
                raise NamedPipeError("Named Pipe I/O cancelled" if cancelled else "Named Pipe I/O deadline exceeded")
            remaining=max(0.0,deadline-self._clock())
            wait_ms=max(1,min(int(self._poll*1000),int(remaining*1000)))
            status=self._api.wait(op,wait_ms)
            if status==WAIT_OBJECT_0:
                ok,count,error=self._api.result(handle,op)
                if not ok:
                    raise NamedPipeError(f"overlapped I/O completion failed (winerror={error})")
                return count
            if status==WAIT_TIMEOUT:
                continue
            if status==WAIT_FAILED:
                self._api.cancel(handle,op)
                self._drain(handle,op)
                raise NamedPipeError("WaitForSingleObject failed while waiting for Pipe I/O")
            self._api.cancel(handle,op)
            self._drain(handle,op)
            raise NamedPipeError(f"unexpected overlapped wait status {status}")
    def read_some(self,pipe_handle:int,maximum:int,timeout_seconds:float,cancel_event:threading.Event)->bytes:
        if type(pipe_handle) is not int or pipe_handle<=0 or type(maximum) is not int or maximum<=0:
            raise NamedPipeError("invalid overlapped Pipe read arguments")
        if isinstance(timeout_seconds,bool) or not isinstance(timeout_seconds,(int,float)) or timeout_seconds<=0:
            raise NamedPipeError("invalid overlapped Pipe read timeout")
        lease=self._owner.operation(pipe_handle) if self._owner is not None else nullcontext(pipe_handle)
        with lease as owned_handle:
            op=self._api.begin_read(owned_handle,maximum)
            try:
                count=self._finish(owned_handle,op,float(timeout_seconds),cancel_event)
                if count<=0 or count>maximum: raise NamedPipeError("overlapped Pipe read returned invalid byte count")
                return bytes(op["buffer"][:count])
            finally:
                self._api.close_operation(op)

    def write_some(self,pipe_handle:int,data:memoryview,timeout_seconds:float,cancel_event:threading.Event)->int:
        if type(pipe_handle) is not int or pipe_handle<=0 or not data:
            raise NamedPipeError("invalid overlapped Pipe write arguments")
        if isinstance(timeout_seconds,bool) or not isinstance(timeout_seconds,(int,float)) or timeout_seconds<=0:
            raise NamedPipeError("invalid overlapped Pipe write timeout")
        raw=bytes(data)
        lease=self._owner.operation(pipe_handle) if self._owner is not None else nullcontext(pipe_handle)
        with lease as owned_handle:
            op=self._api.begin_write(owned_handle,raw)
            try:
                count=self._finish(owned_handle,op,float(timeout_seconds),cancel_event)
                if count<=0 or count>len(raw): raise NamedPipeError("overlapped Pipe write returned invalid byte count")
                return count
            finally:
                self._api.close_operation(op)



class Win32OverlappedPipeAcceptor:
    """Legacy standalone prototype. Production uses windows_pipe_connection.Win32PipeConnection."""
    def __init__(self, *, api=None, owner=None, clock=time.monotonic, poll_interval=0.05, unsafe_without_owner=False, drain_timeout_seconds=5.0):
        if owner is None and unsafe_without_owner is not True:
            raise NamedPipeError("legacy overlapped acceptor requires a PipeHandleOwner or explicit unsafe_without_owner=True")
        if isinstance(drain_timeout_seconds,bool) or not isinstance(drain_timeout_seconds,(int,float)) or drain_timeout_seconds<=0:
            raise NamedPipeError("overlapped cancel drain timeout must be positive")
        self._drain_timeout=float(drain_timeout_seconds)
        self._api=api if api is not None else Win32OverlappedApi()
        self._owner=owner; self._clock=clock
        if isinstance(poll_interval,bool) or not isinstance(poll_interval,(int,float)) or not 0.001<=poll_interval<=0.25:
            raise NamedPipeError("overlapped accept poll interval is invalid")
        self._poll=float(poll_interval)

    def _drain(self,handle,op):
        try:
            self._api.drain_after_cancel(handle,op,timeout_seconds=self._drain_timeout)
        except TypeError:
            self._api.drain_after_cancel(handle,op)
    def accept(self,pipe_handle:int,timeout_seconds:float,cancel_event:threading.Event)->None:
        if type(pipe_handle) is not int or pipe_handle<=0: raise NamedPipeError("invalid Pipe server handle")
        if isinstance(timeout_seconds,bool) or not isinstance(timeout_seconds,(int,float)) or timeout_seconds<=0:
            raise NamedPipeError("invalid ConnectNamedPipe timeout")
        if self._owner is not None and pipe_handle!=self._owner.handle:
            raise NamedPipeError("Pipe server handle does not match owner")
        lease=self._owner.acquire_io(cancel_event) if self._owner is not None else nullcontext(None)
        with lease:
            op=self._api.begin_connect(pipe_handle)
            try:
                if op["immediate"]: return
                if not op["pending"]:
                    raise NamedPipeError(f"ConnectNamedPipe initiation failed (winerror={op['error']})")
                deadline=self._clock()+float(timeout_seconds)
                while True:
                    owner_cancelled=bool(self._owner is not None and self._owner.cancellation_event.is_set())
                    if cancel_event.is_set() or owner_cancelled or self._clock()>=deadline:
                        cancelled=cancel_event.is_set() or owner_cancelled
                        self._api.cancel(pipe_handle,op)
                        self._drain(pipe_handle,op)
                        raise NamedPipeError("Named Pipe accept cancelled" if cancelled else "Named Pipe accept deadline exceeded")
                    remaining=max(0.0,deadline-self._clock())
                    wait_ms=max(1,min(int(self._poll*1000),int(remaining*1000)))
                    status=self._api.wait(op,wait_ms)
                    if status==WAIT_OBJECT_0:
                        ok,_count,error=self._api.result(pipe_handle,op)
                        if not ok: raise NamedPipeError(f"ConnectNamedPipe completion failed (winerror={error})")
                        return
                    if status==WAIT_TIMEOUT: continue
                    self._api.cancel(pipe_handle,op)
                    self._drain(pipe_handle,op)
                    if status==WAIT_FAILED: raise NamedPipeError("WaitForSingleObject failed during ConnectNamedPipe")
                    raise NamedPipeError(f"unexpected ConnectNamedPipe wait status {status}")
            finally:
                self._api.close_operation(op)
