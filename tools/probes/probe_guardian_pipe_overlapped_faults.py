"""Live Windows cancellation/timeout/disconnect probe for overlapped pipe I/O."""
from __future__ import annotations
import ctypes, os, threading, time, uuid
from ctypes import wintypes
if os.name != "nt": raise SystemExit("Windows only")
from xg_platform.windows_overlapped_pipe import Win32OverlappedApi, Win32OverlappedPipeAcceptor, Win32OverlappedPipeTransport
from xg_platform.windows_named_pipe import NamedPipeError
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
class SA(ctypes.Structure): _fields_=[("nLength",wintypes.DWORD),("lpSecurityDescriptor",wintypes.LPVOID),("bInheritHandle",wintypes.BOOL)]
def create_pipe():
 name=r"\\.\pipe\XG_H2C_OVERLAPPED_FAULT_"+uuid.uuid4().hex
 sd=wintypes.LPVOID()
 if not a.ConvertStringSecurityDescriptorToSecurityDescriptorW("D:P(A;;GA;;;SY)(A;;GA;;;OW)",1,ctypes.byref(sd),None): raise OSError(ctypes.get_last_error(),"SDDL")
 sa=SA(ctypes.sizeof(SA),sd,False)
 h=k.CreateNamedPipeW(name,0x00000003|0x40000000|0x00080000,0x00000008,1,4096,4096,0,ctypes.byref(sa))
 err=ctypes.get_last_error()
 if k.LocalFree(sd): raise OSError(ctypes.get_last_error(),"LocalFree")
 if not h or h==ctypes.c_void_p(-1).value: raise OSError(err,"CreateNamedPipeW")
 return name,int(h)
def close_pipe(h,disconnect=False):
 if disconnect: k.DisconnectNamedPipe(h)
 if not k.CloseHandle(h): raise OSError(ctypes.get_last_error(),"CloseHandle")
api=Win32OverlappedApi(); acceptor=Win32OverlappedPipeAcceptor(api=api,poll_interval=0.005); transport=Win32OverlappedPipeTransport(api=api,poll_interval=0.005)
# 1. Accept timeout must cancel and drain before event release.
name,srv=create_pipe()
try:
 try: acceptor.accept(srv,0.12,threading.Event())
 except NamedPipeError as e:
  if "deadline exceeded" not in str(e): raise
  print("ACCEPT_TIMEOUT_CANCEL_DRAIN=PASS")
 else: raise AssertionError("accept unexpectedly succeeded")
 if api._quarantine: raise AssertionError("unexpected OVERLAPPED quarantine")
finally: close_pipe(srv)
# 2. Establish a real connection, then test read timeout and cooperative cancellation.
name,srv=create_pipe(); cli=0; accept_errors=[]
def acceptor_thread():
 try: acceptor.accept(srv,3.0,threading.Event())
 except BaseException as e: accept_errors.append(e)
t=threading.Thread(target=acceptor_thread);t.start()
cli=k.CreateFileW(name,0x80000000|0x40000000,0,None,3,0x40000000,None)
if not cli or cli==ctypes.c_void_p(-1).value: raise OSError(ctypes.get_last_error(),"CreateFileW")
cli=int(cli);t.join(4)
if t.is_alive() or accept_errors: raise RuntimeError(f"accept failed {accept_errors}")
print("FAULT_PROBE_CONNECT=PASS")
try:
 try: transport.read_some(srv,64,0.12,threading.Event())
 except NamedPipeError as e:
  if "deadline exceeded" not in str(e): raise
  print("READ_TIMEOUT_CANCEL_DRAIN=PASS")
 else: raise AssertionError("read timeout unexpectedly succeeded")
 cancel=threading.Event(); setter=threading.Thread(target=lambda:(time.sleep(0.06),cancel.set()));setter.start()
 try: transport.read_some(srv,64,2.0,cancel)
 except NamedPipeError as e:
  if "cancelled" not in str(e): raise
  print("READ_EXPLICIT_CANCEL_DRAIN=PASS")
 else: raise AssertionError("cancelled read unexpectedly succeeded")
 setter.join()
 if api._quarantine: raise AssertionError("unexpected OVERLAPPED quarantine after drained cancellation")
 if not k.CloseHandle(cli): raise OSError(ctypes.get_last_error(),"client CloseHandle")
 cli=0;print("CLIENT_CLOSE_BEFORE_PEER_READ=PASS")
 try: transport.read_some(srv,64,1.0,threading.Event())
 except NamedPipeError: print("PEER_DISCONNECT_DETECTED=PASS")
 else: raise AssertionError("peer disconnect was not detected")
 if api._quarantine: raise AssertionError("unexpected OVERLAPPED quarantine")
finally:
 if cli: k.CloseHandle(cli)
 close_pipe(srv,disconnect=True)
print("NATIVE_FAULT_PATHS=PASS")
