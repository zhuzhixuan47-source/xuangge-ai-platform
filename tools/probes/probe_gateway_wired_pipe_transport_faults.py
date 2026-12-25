"""Live fault probe against the transport actually wired into GatewayHostAdapter."""
from __future__ import annotations
import ctypes, os, threading, time, uuid
from ctypes import wintypes
if os.name!="nt": raise SystemExit("Windows only")
from xg_platform.windows_pipe_transport import Win32OverlappedTransport
from xg_platform.windows_pipe_connection import Win32PipeConnection
from xg_platform.windows_resource_acquisition import ResourceQuarantineRegistry
from xg_platform.windows_named_pipe import NamedPipeError
k=ctypes.WinDLL("kernel32",use_last_error=True);a=ctypes.WinDLL("advapi32",use_last_error=True)
k.CreateNamedPipeW.restype=wintypes.HANDLE;k.CreateNamedPipeW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID]
k.CreateFileW.restype=wintypes.HANDLE;k.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,wintypes.LPVOID,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
k.CloseHandle.restype=wintypes.BOOL;k.CloseHandle.argtypes=[wintypes.HANDLE]
k.DisconnectNamedPipe.restype=wintypes.BOOL;k.DisconnectNamedPipe.argtypes=[wintypes.HANDLE]
a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype=wintypes.BOOL;a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,ctypes.POINTER(wintypes.LPVOID),ctypes.POINTER(wintypes.DWORD)]
k.LocalFree.restype=wintypes.HLOCAL;k.LocalFree.argtypes=[wintypes.HLOCAL]
class SA(ctypes.Structure):_fields_=[("nLength",wintypes.DWORD),("lpSecurityDescriptor",wintypes.LPVOID),("bInheritHandle",wintypes.BOOL)]
def pipe():
 name=r"\\.\pipe\XG_H2C_PROD_TRANSPORT_"+uuid.uuid4().hex;sd=wintypes.LPVOID()
 if not a.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:P(A;;GA;;;SY)(A;;GA;;;OW)",1,ctypes.byref(sd),None):raise OSError(ctypes.get_last_error(),"SDDL")
 sa=SA(ctypes.sizeof(SA),sd,False);h=k.CreateNamedPipeW(name,0x00000003|0x40000000|0x00080000,8,1,4096,4096,0,ctypes.byref(sa));err=ctypes.get_last_error();k.LocalFree(sd)
 if not h or h==ctypes.c_void_p(-1).value:raise OSError(err,"CreateNamedPipeW")
 return name,int(h)
registry=ResourceQuarantineRegistry();transport=Win32OverlappedTransport(quarantine_registry=registry,poll_seconds=.005)
name,srv=pipe();cli=0;accept_errors=[]
def accept():
 try:Win32PipeConnection(srv,poll_seconds=.005).connect_server(timeout_seconds=3,cancel_event=threading.Event())
 except BaseException as e:accept_errors.append(e)
t=threading.Thread(target=accept);t.start();cli=k.CreateFileW(name,0x80000000|0x40000000,0,None,3,0x40000000,None)
if not cli or cli==ctypes.c_void_p(-1).value:raise OSError(ctypes.get_last_error(),"CreateFileW")
cli=int(cli);t.join(4)
if t.is_alive() or accept_errors:raise RuntimeError(str(accept_errors))
print("GATEWAY_WIRED_TRANSPORT_CONNECT=PASS")
try:
 try:transport.read_some(srv,64,.12,threading.Event())
 except NamedPipeError as e:
  if "deadline exceeded" not in str(e):raise
  print("GATEWAY_TRANSPORT_READ_TIMEOUT_DRAIN=PASS")
 else:raise AssertionError("timeout missing")
 if registry.for_pipe(srv):raise AssertionError("timeout operation retained despite confirmed drain")
 cancel=threading.Event();setter=threading.Thread(target=lambda:(time.sleep(.06),cancel.set()));setter.start()
 try:transport.read_some(srv,64,2,cancel)
 except NamedPipeError as e:
  if "cancelled" not in str(e):raise
  print("GATEWAY_TRANSPORT_EXPLICIT_CANCEL_DRAIN=PASS")
 else:raise AssertionError("cancel missing")
 setter.join()
 if registry.for_pipe(srv):raise AssertionError("cancelled operation retained despite confirmed drain")
 if not k.CloseHandle(cli):raise OSError(ctypes.get_last_error(),"client close")
 cli=0
 try:transport.read_some(srv,64,1,threading.Event())
 except NamedPipeError:print("GATEWAY_TRANSPORT_PEER_DISCONNECT=PASS")
 else:raise AssertionError("disconnect not detected")
 if registry.for_pipe(srv):raise AssertionError("unexpected quarantine on terminal disconnect")
finally:
 if cli:k.CloseHandle(cli)
 k.DisconnectNamedPipe(srv)
 if not k.CloseHandle(srv):raise OSError(ctypes.get_last_error(),"server close")
print("GATEWAY_WIRED_NATIVE_FAULT_PATHS=PASS")
