"""Fail-closed security policy and factory for Windows Named Pipe servers.

The factory never starts a service. A created handle is returned only after a
backend confirms the live kernel DACL and owner against the pinned policy.
"""
from __future__ import annotations
import os
import re
from dataclasses import dataclass
from .windows_named_pipe import NamedPipeError
from .windows_service_identity import (
    PIPE_REJECT_REMOTE_CLIENTS, SYSTEM_SID, build_pipe_sddl,
    validate_service_sid,
)
from .windows_pipe_handle_owner import PipeHandleOwner

PIPE_ACCESS_DUPLEX=0x00000003
FILE_FLAG_OVERLAPPED=0x40000000
FILE_FLAG_FIRST_PIPE_INSTANCE=0x00080000
PIPE_TYPE_BYTE=0x00000000
PIPE_READMODE_BYTE=0x00000000
PIPE_WAIT=0x00000000
PIPE_UNLIMITED_INSTANCES=255
_INVALID_HANDLE_VALUES={0,-1}
_PIPE_NAME_RE=re.compile(r"^[A-Za-z0-9_.-]{1,180}$")

class PipeServerSecurityError(NamedPipeError): pass

@dataclass(frozen=True)
class PipeServerSecurityPolicy:
    service_sid:str
    sddl:str
    def __post_init__(self):
        sid=validate_service_sid(self.service_sid)
        if self.service_sid!=sid or self.sddl!=build_pipe_sddl(sid):
            raise PipeServerSecurityError("Pipe server security policy must be canonical and protected")

def build_pipe_server_security_policy(service_sid:str)->PipeServerSecurityPolicy:
    try:
        sid=validate_service_sid(service_sid)
        return PipeServerSecurityPolicy(sid,build_pipe_sddl(sid))
    except Exception as exc:
        raise PipeServerSecurityError("exact canonical service SID is required") from exc

class PipeServerApi:
    def create_named_pipe(self,name,open_mode,pipe_mode,max_instances,out_buffer,in_buffer,default_timeout,security_sddl): raise NotImplementedError
    def verify_live_security(self,handle,policy)->bool: raise NotImplementedError
    def disconnect(self,handle): raise NotImplementedError
    def close(self,handle): raise NotImplementedError

class Win32PipeServerApi:
    """Native CreateNamedPipeW adapter with built-in live security verification."""
    def __init__(self):
        if os.name!="nt": raise PipeServerSecurityError("Named Pipe server creation requires Windows")
        import ctypes
        from ctypes import wintypes
        self.ctypes=ctypes;self.wintypes=wintypes;self._quarantined_handles=[]
        self.k=ctypes.WinDLL("kernel32",use_last_error=True);self.a=ctypes.WinDLL("advapi32",use_last_error=True)
        self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype=wintypes.BOOL
        self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,ctypes.POINTER(wintypes.LPVOID),ctypes.POINTER(wintypes.DWORD)]
        self.k.LocalFree.restype=wintypes.HLOCAL;self.k.LocalFree.argtypes=[wintypes.HLOCAL]
        self.k.CreateNamedPipeW.restype=wintypes.HANDLE
        self.k.CreateNamedPipeW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID]
        self.k.DisconnectNamedPipe.restype=wintypes.BOOL;self.k.DisconnectNamedPipe.argtypes=[wintypes.HANDLE]
        self.k.CloseHandle.restype=wintypes.BOOL;self.k.CloseHandle.argtypes=[wintypes.HANDLE]
        from .windows_pipe_security import Win32PipeSecurityVerifier
        self._security_verifier=Win32PipeSecurityVerifier()
    def create_named_pipe(self,name,open_mode,pipe_mode,max_instances,out_buffer,in_buffer,default_timeout,security_sddl):
        descriptor=self.wintypes.LPVOID();size=self.wintypes.DWORD(0)
        if not self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(security_sddl,1,self.ctypes.byref(descriptor),self.ctypes.byref(size)):
            raise PipeServerSecurityError(f"security descriptor conversion failed (winerror={self.ctypes.get_last_error()})")
        class SECURITY_ATTRIBUTES(self.ctypes.Structure):
            _fields_=[("nLength",self.wintypes.DWORD),("lpSecurityDescriptor",self.wintypes.LPVOID),("bInheritHandle",self.wintypes.BOOL)]
        sa=SECURITY_ATTRIBUTES(self.ctypes.sizeof(SECURITY_ATTRIBUTES),descriptor,False)
        value=0
        try:
            handle=self.k.CreateNamedPipeW(name,open_mode,pipe_mode,max_instances,out_buffer,in_buffer,default_timeout,self.ctypes.byref(sa))
            value=int(self.ctypes.cast(handle,self.ctypes.c_void_p).value or 0)
            if value in _INVALID_HANDLE_VALUES or value==self.ctypes.c_void_p(-1).value:
                value=0
                raise PipeServerSecurityError(f"CreateNamedPipeW failed (winerror={self.ctypes.get_last_error()})")
            return value
        finally:
            if self.k.LocalFree(descriptor):
                if value:
                    if not self.k.CloseHandle(value):
                        self._quarantined_handles.append(value)
                        raise PipeServerSecurityError("LocalFree failed and pipe CloseHandle failed; raw handle quarantined")
                raise PipeServerSecurityError("LocalFree failed for pipe security descriptor")
    def verify_live_security(self,handle,policy):
        try:
            return self._security_verifier.verify_live_security(handle,policy) is True
        except BaseException:return False
    def verify_process_service_identity(self,service_sid):
        from .windows_service_identity import GuardianServiceIdentity
        identity=GuardianServiceIdentity()
        resolved=identity.resolve_sid()
        if resolved.casefold()!=service_sid.casefold():
            raise PipeServerSecurityError("requested SID does not match the installed Guardian service SID")
        identity.assert_process_is_service(os.getpid(),resolved)
        return True
    def disconnect(self,handle):
        if not self.k.DisconnectNamedPipe(handle):
            error=self.ctypes.get_last_error()
            if error!=233: raise PipeServerSecurityError(f"DisconnectNamedPipe failed (winerror={error})")
    def close(self,handle):
        if not self.k.CloseHandle(handle): raise PipeServerSecurityError(f"CloseHandle failed (winerror={self.ctypes.get_last_error()})")

class PipeServerFactory:
    @classmethod
    def for_native_windows_service(cls, *, service_sid: str, buffer_size: int = 65536):
        """Build the production factory with the exact built-in Win32 adapter.

        The general constructor remains an explicit test seam for injected fake
        APIs. Production composition must use this entrypoint; it accepts no
        API object and rejects adapter substitution or subclassing.
        """
        if os.name != "nt":
            raise PipeServerSecurityError("native Guardian pipe factory requires Windows")
        api = Win32PipeServerApi()
        if type(api) is not Win32PipeServerApi:
            raise PipeServerSecurityError("production pipe factory requires the exact native Win32 adapter")
        return cls(api=api, service_sid=service_sid, buffer_size=buffer_size)

    def __init__(self,*,api:PipeServerApi,service_sid:str,buffer_size:int=65536):
        self.policy=build_pipe_server_security_policy(service_sid)
        if isinstance(buffer_size,bool) or type(buffer_size) is not int or not 4096<=buffer_size<=1048576:
            raise PipeServerSecurityError("Pipe buffer size must be 4 KiB..1 MiB")
        if not callable(getattr(api,"create_named_pipe",None)) or not callable(getattr(api,"verify_live_security",None)):
            raise PipeServerSecurityError("CreateNamedPipeW and live security verification APIs are required")
        if not callable(getattr(api,"verify_process_service_identity",None)):
            raise PipeServerSecurityError("current process Guardian Service SID membership verifier is mandatory")
        if not callable(getattr(api,"disconnect",None)) or not callable(getattr(api,"close",None)):
            raise PipeServerSecurityError("native handle teardown APIs are required")
        self._api=api;self._buffer=buffer_size;self._quarantine=[]
    QUARANTINE_CAP=64
    @property
    def quarantined_count(self):
        return len(self._quarantine)
    def retry_quarantined_close(self,*,audit_record_id):
        """G-11 maintenance exit: retry quarantined owners (audit-gated).

        Returns (recovered, remaining). Owners whose native close outcome
        is uncertain stay quarantined; create() refuses new pipes while
        the quarantine is at capacity, bounding retention.
        """
        recovered=0;remaining=[]
        for owner in self._quarantine:
            try:
                owner.maintenance_retry_close(audit_record_id=audit_record_id)
            except BaseException:
                remaining.append(owner)
            else:
                recovered+=1
        self._quarantine=remaining
        return recovered,len(remaining)
    def create(self,pipe_name:str)->PipeHandleOwner:
        if len(self._quarantine)>=self.QUARANTINE_CAP:
            raise PipeServerSecurityError("Pipe quarantine at capacity; maintenance retry required before creating more pipes")
        if not isinstance(pipe_name,str) or not _PIPE_NAME_RE.fullmatch(pipe_name):
            raise PipeServerSecurityError("Pipe name must be a simple local name without path separators")
        try:
            identity_ok=self._api.verify_process_service_identity(self.policy.service_sid)
        except BaseException as exc:
            raise PipeServerSecurityError("current process is not verified as the pinned Guardian service") from exc
        if identity_ok is not True:
            raise PipeServerSecurityError("current process Guardian Service SID membership is not verified")
        full_name=chr(92)*2+"."+chr(92)+"pipe"+chr(92)+pipe_name
        open_mode=PIPE_ACCESS_DUPLEX|FILE_FLAG_OVERLAPPED|FILE_FLAG_FIRST_PIPE_INSTANCE
        pipe_mode=PIPE_TYPE_BYTE|PIPE_READMODE_BYTE|PIPE_WAIT|PIPE_REJECT_REMOTE_CLIENTS
        handle=self._api.create_named_pipe(full_name,open_mode,pipe_mode,1,self._buffer,self._buffer,0,self.policy.sddl)
        if type(handle) is not int or handle<=0:
            raise PipeServerSecurityError("CreateNamedPipeW returned an invalid handle")
        owner=PipeHandleOwner(handle,api=self._api,disconnect_required=True)
        try:
            verified=self._api.verify_live_security(handle,self.policy)
        except BaseException:
            verified=False
        if verified is not True:
            try:owner.close(1.0)
            except BaseException as exc:
                self._quarantine.append(owner)
                raise PipeServerSecurityError("live Pipe DACL/owner verification failed; handle quarantined") from exc
            raise PipeServerSecurityError("live Pipe DACL/owner verification failed; handle closed")
        return owner
