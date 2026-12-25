"""Live local Windows Named Pipe overlapped accept + bidirectional byte roundtrip probe.

Uses a unique temporary pipe and an owner-rights DACL for the current process.
It does not use or claim the Guardian service identity/security verifier.
"""
from __future__ import annotations
import ctypes, os, threading, uuid
from ctypes import wintypes
if os.name != "nt": raise SystemExit("Windows only")
from xg_platform.windows_overlapped_pipe import Win32OverlappedApi, Win32OverlappedPipeAcceptor, Win32OverlappedPipeTransport

k=ctypes.WinDLL("kernel32",use_last_error=True); a=ctypes.WinDLL("advapi32",use_last_error=True)
k.CreateNamedPipeW.restype=wintypes.HANDLE
k.CreateNamedPipeW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID]
k.CreateFileW.restype=wintypes.HANDLE
k.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
k.DisconnectNamedPipe.restype=wintypes.BOOL;k.DisconnectNamedPipe.argtypes=[wintypes.HANDLE]
k.CloseHandle.restype=wintypes.BOOL;k.CloseHandle.argtypes=[wintypes.HANDLE]
a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype=wintypes.BOOL
a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,ctypes.POINTER(wintypes.LPVOID),ctypes.POINTER(wintypes.DWORD)]
k.LocalFree.restype=wintypes.HLOCAL;k.LocalFree.argtypes=[wintypes.HLOCAL]
name=r"\\.\pipe\XG_H2C_OVERLAPPED_ROUNDTRIP_"+uuid.uuid4().hex
sd=wintypes.LPVOID()
if not a.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:P(A;;GA;;;SY)(A;;GA;;;OW)",1,ctypes.byref(sd),None): raise OSError(ctypes.get_last_error(),"SDDL conversion")
class SA(ctypes.Structure): _fields_=[("nLength",wintypes.DWORD),("lpSecurityDescriptor",wintypes.LPVOID),("bInheritHandle",wintypes.BOOL)]
sa=SA(ctypes.sizeof(SA),sd,False)
server=client=0
try:
    server=int(k.CreateNamedPipeW(name,0x00000003|0x40000000|0x00080000,0x00000000|0x00000000|0x00000000|0x00000008,1,4096,4096,0,ctypes.byref(sa)) or 0)
    if server in (0,ctypes.c_void_p(-1).value): raise OSError(ctypes.get_last_error(),"CreateNamedPipeW")
    print("CREATE_TEMP_PIPE=PASS")
finally:
    if k.LocalFree(sd): raise OSError(ctypes.get_last_error(),"LocalFree security descriptor")

api=Win32OverlappedApi(); acceptor=Win32OverlappedPipeAcceptor(api=api,poll_interval=0.01); transport=Win32OverlappedPipeTransport(api=api,poll_interval=0.01)
accept_result=[]; accept_error=[]
def accept_server():
    try: acceptor.accept(server,5.0,threading.Event()); accept_result.append(True)
    except BaseException as e: accept_error.append(e)
t=threading.Thread(target=accept_server,daemon=True); t.start()
try:
    client=int(k.CreateFileW(name,0x80000000|0x40000000,0,None,3,0x40000000,None) or 0)
    if client in (0,ctypes.c_void_p(-1).value): raise OSError(ctypes.get_last_error(),"CreateFileW client")
    t.join(6.0)
    if t.is_alive(): raise RuntimeError("ConnectNamedPipe did not finish before deadline")
    if accept_error: raise accept_error[0]
    if not accept_result: raise RuntimeError("ConnectNamedPipe did not report connected")
    print("CONNECT_NAMED_PIPE_OVERLAPPED=PASS")
    n=transport.write_some(server,memoryview(b"guardian-probe"),3.0,threading.Event())
    data=transport.read_some(client,64,3.0,threading.Event())
    if n!=len(b"guardian-probe") or data!=b"guardian-probe": raise RuntimeError(f"server-to-client mismatch {n=} {data=}")
    print("SERVER_TO_CLIENT_OVERLAPPED=PASS")
    n=transport.write_some(client,memoryview(b"gateway-ack"),3.0,threading.Event())
    data=transport.read_some(server,64,3.0,threading.Event())
    if n!=len(b"gateway-ack") or data!=b"gateway-ack": raise RuntimeError(f"client-to-server mismatch {n=} {data=}")
    print("CLIENT_TO_SERVER_OVERLAPPED=PASS")
finally:
    if t.is_alive(): t.join(1.0)
    if client:
        if not k.CloseHandle(client): print("CLIENT_CLOSE_FAILED",ctypes.get_last_error())
        else: print("CLIENT_CLOSE=PASS")
    if server:
        k.DisconnectNamedPipe(server)
        if not k.CloseHandle(server): print("SERVER_CLOSE_FAILED",ctypes.get_last_error())
        else: print("SERVER_CLOSE=PASS")
