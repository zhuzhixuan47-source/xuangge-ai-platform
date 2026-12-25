"""Fail-closed Named Pipe primitives for the ToolGateway service boundary."""
from __future__ import annotations
import os, re, secrets, time, threading
from dataclasses import dataclass
from typing import Protocol
from .windows_service_identity import PIPE_REJECT_REMOTE_CLIENTS, ServiceIdentity, ServiceIdentityError, build_pipe_sddl, validate_service_sid
PIPE_ACCESS_DUPLEX=0x00000003
FILE_FLAG_FIRST_PIPE_INSTANCE=0x00080000
FILE_FLAG_OVERLAPPED=0x40000000
PIPE_TYPE_BYTE=0x00000000
PIPE_READMODE_BYTE=0x00000000
PIPE_WAIT=0x00000000
GENERIC_READ=0x80000000
GENERIC_WRITE=0x40000000
OPEN_EXISTING=3
INVALID_HANDLE_VALUE=-1
PIPE_BUFFER_SIZE=4096
_HANDSHAKE_TTL_SECONDS=10.0
_PIPE_NAME_RE=re.compile(r"^\\\\\.\\pipe\\XGPlatformGateway\.([0-9a-f]{32})$")
class NamedPipeError(ServiceIdentityError):
    """Named Pipe setup or peer authentication failed."""
def build_session_pipe_name(session_id: str) -> str:
    if not isinstance(session_id,str) or not re.fullmatch(r"[0-9a-f]{32}",session_id):
        raise NamedPipeError("invalid pipe session identifier")
    return rf"\\.\pipe\XGPlatformGateway.{session_id}"
def validate_session_pipe_name(pipe_name: str) -> str:
    if not isinstance(pipe_name,str) or not _PIPE_NAME_RE.fullmatch(pipe_name):
        raise NamedPipeError("pipe name is outside the platform session namespace")
    return pipe_name
def server_pipe_open_mode() -> int:
    return PIPE_ACCESS_DUPLEX|FILE_FLAG_FIRST_PIPE_INSTANCE|FILE_FLAG_OVERLAPPED
def client_pipe_flags() -> int:
    return FILE_FLAG_OVERLAPPED
def server_pipe_mode() -> int:
    return PIPE_TYPE_BYTE|PIPE_READMODE_BYTE|PIPE_WAIT|PIPE_REJECT_REMOTE_CLIENTS
class NamedPipeApi(Protocol):
    def get_client_pid(self,pipe_handle:int)->int: ...
    def get_server_pid(self,pipe_handle:int)->int: ...
def authenticate_worker_client(pipe_handle:int,expected_worker_pid:int,api:NamedPipeApi)->int:
    try:
        actual=api.get_client_pid(pipe_handle)
        ServiceIdentity.assert_worker_pipe_peer(actual,expected_worker_pid)
        return actual
    except Exception as exc:
        raise NamedPipeError("Worker pipe client identity verification failed") from exc
def authenticate_gateway_server(pipe_handle:int,expected_gateway_pid:int,service_sid:str,pipe_api:NamedPipeApi,identity_api=None)->int:
    try:
        actual=pipe_api.get_server_pid(pipe_handle)
        ServiceIdentity().assert_gateway_pipe_peer(actual,expected_gateway_pid,validate_service_sid(service_sid),identity_api)
        return actual
    except Exception as exc:
        raise NamedPipeError("Gateway pipe server identity verification failed") from exc
@dataclass(frozen=True)
class HandshakeChallenge:
    request_id:str
    challenge:str
@dataclass(frozen=True)
class _PendingChallenge:
    worker_pid:int
    challenge:str
    expires_at:float
class HandshakeRegistry:
    """Single-use, PID-bound, short-lived anti-replay challenge registry."""
    def __init__(self,*,ttl_seconds:float=_HANDSHAKE_TTL_SECONDS,max_pending:int=1024,clock=time.monotonic):
        if isinstance(ttl_seconds,bool) or not isinstance(ttl_seconds,(int,float)) or not 1<=ttl_seconds<=30:
            raise NamedPipeError("handshake TTL must be between 1 and 30 seconds")
        if isinstance(max_pending,bool) or not isinstance(max_pending,int) or not 1<=max_pending<=65536:
            raise NamedPipeError("handshake pending limit must be between 1 and 65536")
        self._ttl=float(ttl_seconds); self._max_pending=max_pending; self._clock=clock; self._pending={}; self._lock=threading.Lock()
    def issue(self,worker_pid:int)->HandshakeChallenge:
        if isinstance(worker_pid,bool) or not isinstance(worker_pid,int) or worker_pid<=0:
            raise NamedPipeError("invalid Worker PID")
        request_id=secrets.token_hex(16); challenge=secrets.token_hex(32)
        now=self._clock()
        with self._lock:
            self._pending={key:value for key,value in self._pending.items() if value.expires_at>=now}
            if len(self._pending)>=self._max_pending:
                raise NamedPipeError("handshake pending challenge capacity is exhausted")
            self._pending[request_id]=_PendingChallenge(worker_pid,challenge,now+self._ttl)
        return HandshakeChallenge(request_id,challenge)
    def consume(self,request_id:str,challenge:str,worker_pid:int)->None:
        if not isinstance(request_id,str) or not re.fullmatch(r"[0-9a-f]{32}",request_id):
            raise NamedPipeError("invalid handshake request ID")
        if isinstance(worker_pid,bool) or not isinstance(worker_pid,int) or worker_pid<=0:
            raise NamedPipeError("invalid Worker PID")
        with self._lock:
            pending=self._pending.pop(request_id,None)
        if pending is None: raise NamedPipeError("unknown or replayed handshake")
        if self._clock()>pending.expires_at: raise NamedPipeError("handshake challenge expired")
        if worker_pid!=pending.worker_pid or not isinstance(challenge,str) or not secrets.compare_digest(challenge,pending.challenge):
            raise NamedPipeError("handshake challenge or Worker PID mismatch")
class _Win32NamedPipeApi:
    """Explicit Win32 adapter. Importing the module never creates a pipe."""
    def __init__(self):
        if os.name!="nt": raise NamedPipeError("Named Pipe operations require Windows")
        import ctypes
        from ctypes import wintypes
        self.ctypes=ctypes; self.wintypes=wintypes
        self.kernel32=ctypes.WinDLL("kernel32",use_last_error=True)
        self.advapi32=ctypes.WinDLL("advapi32",use_last_error=True)
        class SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_=[("nLength",wintypes.DWORD),("lpSecurityDescriptor",wintypes.LPVOID),("bInheritHandle",wintypes.BOOL)]
        self.SECURITY_ATTRIBUTES=SECURITY_ATTRIBUTES
        self.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype=wintypes.BOOL
        self.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,ctypes.POINTER(wintypes.LPVOID),ctypes.POINTER(wintypes.DWORD)]
        self.kernel32.CreateNamedPipeW.restype=wintypes.HANDLE
        self.kernel32.CreateNamedPipeW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,ctypes.POINTER(SECURITY_ATTRIBUTES)]
        self.kernel32.CreateFileW.restype=wintypes.HANDLE
        self.kernel32.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
        self.kernel32.GetNamedPipeClientProcessId.restype=wintypes.BOOL
        self.kernel32.GetNamedPipeClientProcessId.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.ULONG)]
        self.kernel32.GetNamedPipeServerProcessId.restype=wintypes.BOOL
        self.kernel32.GetNamedPipeServerProcessId.argtypes=[wintypes.HANDLE,ctypes.POINTER(wintypes.ULONG)]
        self.kernel32.CloseHandle.restype=wintypes.BOOL
        self.kernel32.CloseHandle.argtypes=[wintypes.HANDLE]
        self.kernel32.DisconnectNamedPipe.restype=wintypes.BOOL
        self.kernel32.DisconnectNamedPipe.argtypes=[wintypes.HANDLE]
        self.kernel32.LocalFree.restype=wintypes.HLOCAL
        self.kernel32.LocalFree.argtypes=[wintypes.HLOCAL]
    def _error(self,operation):
        return NamedPipeError(f"Windows Named Pipe operation failed: {operation} (winerror={self.ctypes.get_last_error()})")
    def create_server_pipe(self,pipe_name:str,service_sid:str)->int:
        name=validate_session_pipe_name(pipe_name); sddl=build_pipe_sddl(validate_service_sid(service_sid))
        descriptor=self.wintypes.LPVOID()
        if not self.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl,1,self.ctypes.byref(descriptor),None):
            raise self._error("ConvertStringSecurityDescriptorToSecurityDescriptorW")
        handle=None
        try:
            attrs=self.SECURITY_ATTRIBUTES()
            attrs.nLength=self.ctypes.sizeof(self.SECURITY_ATTRIBUTES); attrs.lpSecurityDescriptor=descriptor; attrs.bInheritHandle=False
            handle=self.kernel32.CreateNamedPipeW(name,server_pipe_open_mode(),server_pipe_mode(),1,PIPE_BUFFER_SIZE,PIPE_BUFFER_SIZE,0,self.ctypes.byref(attrs))
            if handle==self.ctypes.c_void_p(INVALID_HANDLE_VALUE).value or not handle: raise self._error("CreateNamedPipeW")
            return int(handle)
        finally:
            if self.kernel32.LocalFree(descriptor):
                if handle and handle!=self.ctypes.c_void_p(INVALID_HANDLE_VALUE).value: self.kernel32.CloseHandle(handle)
                raise NamedPipeError("LocalFree failed while releasing Pipe security descriptor")
    def open_client_pipe(self,pipe_name:str)->int:
        name=validate_session_pipe_name(pipe_name)
        handle=self.kernel32.CreateFileW(name,GENERIC_READ|GENERIC_WRITE,0,None,OPEN_EXISTING,client_pipe_flags(),None)
        if handle==self.ctypes.c_void_p(INVALID_HANDLE_VALUE).value or not handle: raise self._error("CreateFileW")
        return int(handle)
    def get_client_pid(self,pipe_handle:int)->int:
        pid=self.wintypes.ULONG(0)
        if not self.kernel32.GetNamedPipeClientProcessId(pipe_handle,self.ctypes.byref(pid)): raise self._error("GetNamedPipeClientProcessId")
        if not pid.value: raise NamedPipeError("Pipe client PID is zero")
        return int(pid.value)
    def get_server_pid(self,pipe_handle:int)->int:
        pid=self.wintypes.ULONG(0)
        if not self.kernel32.GetNamedPipeServerProcessId(pipe_handle,self.ctypes.byref(pid)): raise self._error("GetNamedPipeServerProcessId")
        if not pid.value: raise NamedPipeError("Pipe server PID is zero")
        return int(pid.value)
    def disconnect(self,pipe_handle:int)->None:
        if not self.kernel32.DisconnectNamedPipe(pipe_handle): raise self._error("DisconnectNamedPipe")
    def close(self,pipe_handle:int)->None:
        if not self.kernel32.CloseHandle(pipe_handle): raise self._error("CloseHandle")

import json
import struct
import threading

def _unique_json_object(pairs):
    result={}
    for key,value in pairs:
        if key in result: raise ValueError("duplicate JSON object key")
        result[key]=value
    return result

def _reject_json_constant(value):
    raise ValueError("non-standard JSON constant")

def _strict_json_loads(raw):
    return json.loads(raw,object_pairs_hook=_unique_json_object,parse_constant=_reject_json_constant)

MAX_PIPE_FRAME_BYTES = 64 * 1024
_PIPE_FRAME_HEADER = struct.Struct("!I")
_PIPE_IO_POLL_SECONDS = 0.05

class PipeTransportApi(Protocol):
    """Bounded transport operations; implementations must honor timeout/cancel."""
    def read_some(self, pipe_handle: int, maximum: int, timeout_seconds: float, cancel_event: threading.Event) -> bytes: ...
    def write_some(self, pipe_handle: int, data: memoryview, timeout_seconds: float, cancel_event: threading.Event) -> int: ...


def _remaining(deadline: float, clock) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise NamedPipeError("Named Pipe I/O deadline exceeded")
    # The concrete OVERLAPPED transport owns short polling intervals. Passing
    # only one poll interval here would turn an ordinary quiet pipe into a
    # premature channel timeout instead of honoring the frame deadline.
    return remaining


class PipeChannel:
    """Length-prefixed strict-JSON channel with bounded I/O and cancellation.

    Transport methods must be cancellation-aware and return promptly. The
    channel never retries a partially transmitted frame after an error.
    """
    def __init__(self, pipe_handle: int, transport: PipeTransportApi, *,
                 max_frame_bytes: int = MAX_PIPE_FRAME_BYTES, clock=time.monotonic):
        if isinstance(pipe_handle, bool) or not isinstance(pipe_handle, int) or pipe_handle <= 0:
            raise NamedPipeError("invalid Pipe handle")
        if isinstance(max_frame_bytes, bool) or not isinstance(max_frame_bytes, int) or not 1 <= max_frame_bytes <= MAX_PIPE_FRAME_BYTES:
            raise NamedPipeError("invalid Pipe frame limit")
        self._handle=pipe_handle; self._transport=transport; self._max=max_frame_bytes; self._clock=clock
        self._send_lock=threading.Lock(); self._recv_lock=threading.Lock()
        self._state_lock=threading.Lock(); self._poisoned=False

    def _ensure_usable(self) -> None:
        with self._state_lock:
            if self._poisoned:
                raise NamedPipeError("Named Pipe channel is poisoned after an earlier I/O or protocol failure")

    def _poison(self) -> None:
        with self._state_lock:
            self._poisoned=True

    def _read_exact(self, size: int, deadline: float, cancel_event: threading.Event) -> bytes:
        chunks=[]; received=0
        while received < size:
            self._ensure_usable()
            if cancel_event.is_set(): raise NamedPipeError("Named Pipe read cancelled")
            try:
                chunk=self._transport.read_some(self._handle,size-received,_remaining(deadline,self._clock),cancel_event)
            except BaseException:
                self._poison()
                raise
            if not isinstance(chunk,bytes) or not chunk:
                self._poison()
                raise NamedPipeError("Named Pipe closed during frame read")
            if len(chunk)>size-received:
                self._poison()
                raise NamedPipeError("transport returned more bytes than requested")
            chunks.append(chunk); received+=len(chunk)
        return b"".join(chunks)

    def _write_all(self, data: bytes, deadline: float, cancel_event: threading.Event) -> None:
        view=memoryview(data); sent=0
        while sent < len(view):
            self._ensure_usable()
            if cancel_event.is_set():
                if sent:
                    self._poison()
                raise NamedPipeError("Named Pipe write cancelled")
            try:
                count=self._transport.write_some(self._handle,view[sent:],_remaining(deadline,self._clock),cancel_event)
            except BaseException:
                self._poison()
                raise
            if isinstance(count,bool) or not isinstance(count,int) or count<=0 or count>len(view)-sent:
                self._poison()
                raise NamedPipeError("Named Pipe transport made invalid write progress")
            sent+=count

    def send(self, message: dict, *, timeout_seconds: float = 5.0,
             cancel_event: threading.Event | None = None) -> None:
        if isinstance(timeout_seconds,bool) or not isinstance(timeout_seconds,(int,float)) or not 0.05 <= timeout_seconds <= 30:
            raise NamedPipeError("Pipe send timeout must be between 0.05 and 30 seconds")
        if not isinstance(message,dict): raise NamedPipeError("Pipe message must be a JSON object")
        try: body=json.dumps(message,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode("utf-8")
        except (TypeError,ValueError,UnicodeError) as exc: raise NamedPipeError("Pipe message is not strict JSON") from exc
        if not body or len(body)>self._max: raise NamedPipeError("Pipe frame exceeds configured limit")
        frame=_PIPE_FRAME_HEADER.pack(len(body))+body
        cancel=cancel_event if cancel_event is not None else threading.Event()
        deadline=self._clock()+float(timeout_seconds)
        with self._send_lock:
            self._ensure_usable()
            try:
                self._write_all(frame,deadline,cancel)
            except BaseException:
                # A partially emitted frame cannot be safely retried on this byte stream.
                self._poison()
                raise

    def receive(self, *, timeout_seconds: float = 5.0,
                cancel_event: threading.Event | None = None) -> dict:
        if isinstance(timeout_seconds,bool) or not isinstance(timeout_seconds,(int,float)) or not 0.05 <= timeout_seconds <= 30:
            raise NamedPipeError("Pipe receive timeout must be between 0.05 and 30 seconds")
        cancel=cancel_event if cancel_event is not None else threading.Event()
        deadline=self._clock()+float(timeout_seconds)
        with self._recv_lock:
            self._ensure_usable()
            try:
                header=self._read_exact(_PIPE_FRAME_HEADER.size,deadline,cancel)
                size=_PIPE_FRAME_HEADER.unpack(header)[0]
                if size==0 or size>self._max:
                    raise NamedPipeError("invalid or oversized Pipe frame")
                body=self._read_exact(size,deadline,cancel)
                try:
                    message=_strict_json_loads(body.decode("utf-8"))
                except (UnicodeError,ValueError,json.JSONDecodeError) as exc:
                    raise NamedPipeError("Pipe frame is not strict UTF-8 JSON") from exc
                if not isinstance(message,dict):
                    raise NamedPipeError("Pipe frame root must be a JSON object")
                return message
            except BaseException:
                # A failed/invalid frame consumes an unknown stream prefix; never reuse it.
                self._poison()
                raise


def validate_worker_request(message: dict, expected_worker_pid: int) -> None:
    if type(expected_worker_pid) is not int or expected_worker_pid<=0:
        raise NamedPipeError("expected Worker PID is invalid")
    if not isinstance(message,dict) or set(message)!={"request_id","challenge","worker_pid","payload"}:
        raise NamedPipeError("Worker request has an invalid field set")
    if not isinstance(message["request_id"],str) or not re.fullmatch(r"[0-9a-f]{32}",message["request_id"]):
        raise NamedPipeError("Worker request ID is invalid")
    if not isinstance(message["challenge"],str) or not re.fullmatch(r"[0-9a-f]{64}",message["challenge"]):
        raise NamedPipeError("Worker challenge is invalid")
    if type(message["worker_pid"]) is not int or message["worker_pid"]!=expected_worker_pid:
        raise NamedPipeError("Worker request PID mismatch")
    if not isinstance(message["payload"],dict): raise NamedPipeError("Worker payload must be an object")


def validate_gateway_response(message: dict, expected_request_id: str) -> None:
    if not isinstance(message,dict) or set(message)!={"request_id","status","result"}:
        raise NamedPipeError("Gateway response has an invalid field set")
    if (not isinstance(expected_request_id,str)
            or not re.fullmatch(r"[0-9a-f]{32}",expected_request_id)
            or not isinstance(message["request_id"],str)
            or not re.fullmatch(r"[0-9a-f]{32}",message["request_id"])
            or message["request_id"]!=expected_request_id):
        raise NamedPipeError("Gateway response request ID mismatch")
    if (not isinstance(message["status"],str)
            or message["status"] not in {"accepted","rejected","unknown"}):
        raise NamedPipeError("Gateway response status is invalid")
    if not isinstance(message["result"],dict): raise NamedPipeError("Gateway response result must be an object")
