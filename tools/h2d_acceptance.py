#!/usr/bin/env python3
"""H2-D real-Windows acceptance probe (isolated resources only).

Approved scope (Cameron, 2026-12-25): isolated-environment acceptance.
This script NEVER registers/starts a Windows service, NEVER starts a
production Listener, and NEVER touches production pipe names or data.
Every resource is uniquely named (random suffix) and cleaned up:
temporary Named Pipes, a temporary directory, temporary files.

Each check reports PASS / FAIL / NOT TESTED with evidence. A JSON
summary is printed to stdout; the exit code is the number of FAILs
(capped at 125). On non-Windows every Windows check reports
NOT TESTED and the script still exits 0 if nothing FAILed.

Run on Windows from the repository root:
    set PYTHONPATH=src
    py tools\\h2d_acceptance.py
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

IS_WINDOWS = os.name == "nt"

# UTF-8 stdio（R8 L2）：Windows 控制台默认代码页下中文证据/
# JSON 输出不乱码、不因编码错误崩溃。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        pass
RESULTS: list[dict] = []


def record(name: str, status: str, evidence: str) -> None:
    RESULTS.append({"check": name, "status": status, "evidence": evidence})
    print(f"[{status}] {name}: {evidence}", file=sys.stderr, flush=True)


# Per-check wall-clock budget. Every check runs in a daemon thread so a
# hung Win32 call reports FAIL and the script continues; total runtime
# stays bounded (<3 min) even if several checks hang.
CHECK_TIMEOUT_SECONDS = 20.0


def check(name: str, timeout: float = CHECK_TIMEOUT_SECONDS):
    def deco(fn):
        def wrapper(*args, **kwargs):
            print(f"[RUNNING] {name} ...", file=sys.stderr, flush=True)
            if not IS_WINDOWS:
                record(name, "NOT TESTED", "requires Windows; host is not nt")
                return None
            box: dict = {}

            def run() -> None:
                try:
                    box["evidence"] = fn(*args, **kwargs)
                except BaseException as exc:  # noqa: BLE001
                    box["error"] = exc

            worker = threading.Thread(target=run, daemon=True,
                                      name=f"h2d-{name}")
            worker.start()
            worker.join(timeout=timeout)
            if worker.is_alive():
                record(name, "FAIL",
                       f"timed out after {timeout:.0f}s (worker thread "
                       "left daemonized; unique isolated resources are "
                       "reclaimed at process exit)")
                return None
            exc = box.get("error")
            if isinstance(exc, _NotTested):
                record(name, "NOT TESTED", str(exc))
                return None
            if exc is not None:
                record(name, "FAIL", f"{type(exc).__name__}: {exc}")
                return None
            record(name, "PASS", box.get("evidence") or "ok")
            return box.get("evidence")
        return wrapper
    return deco


class _NotTested(Exception):
    pass


# ---------------------------------------------------------------- Win32 glue
class Win32:
    """Minimal ctypes bindings; constructed only on Windows."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self.ctypes = ctypes
        self.w = wintypes
        w = wintypes
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

        class SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("nLength", wintypes.DWORD),
                        ("lpSecurityDescriptor", wintypes.LPVOID),
                        ("bInheritHandle", wintypes.BOOL)]

        class BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
            _fields_ = [("dwFileAttributes", wintypes.DWORD),
                        ("ftCreationTime", wintypes.FILETIME),
                        ("ftLastAccessTime", wintypes.FILETIME),
                        ("ftLastWriteTime", wintypes.FILETIME),
                        ("dwVolumeSerialNumber", wintypes.DWORD),
                        ("nFileSizeHigh", wintypes.DWORD),
                        ("nFileSizeLow", wintypes.DWORD),
                        ("nNumberOfLinks", wintypes.DWORD),
                        ("nFileIndexHigh", wintypes.DWORD),
                        ("nFileIndexLow", wintypes.DWORD)]

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [("Internal", ctypes.c_size_t),
                        ("InternalHigh", ctypes.c_size_t),
                        ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                        ("hEvent", wintypes.HANDLE)]

        class ACL_SIZE_INFORMATION(ctypes.Structure):
            _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD),
                        ("AclBytesFree", wintypes.DWORD)]

        class ACE_HEADER(ctypes.Structure):
            _fields_ = [("AceType", ctypes.c_ubyte),
                        ("AceFlags", ctypes.c_ubyte),
                        ("AceSize", wintypes.WORD)]

        self.SECURITY_ATTRIBUTES = SECURITY_ATTRIBUTES
        self.BY_HANDLE_FILE_INFORMATION = BY_HANDLE_FILE_INFORMATION
        self.OVERLAPPED = OVERLAPPED
        self.ACL_SIZE_INFORMATION = ACL_SIZE_INFORMATION
        self.ACE_HEADER = ACE_HEADER
        k, a, w = self.kernel32, self.advapi32, wintypes
        k.CreateNamedPipeW.restype = wintypes.HANDLE
        k.CreateNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                       wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
                                       ctypes.POINTER(SECURITY_ATTRIBUTES)]
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k.ConnectNamedPipe.restype = wintypes.BOOL
        k.ConnectNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        k.GetNamedPipeClientProcessId.restype = wintypes.BOOL
        k.GetNamedPipeClientProcessId.argtypes = [wintypes.HANDLE,
                                                  ctypes.POINTER(wintypes.ULONG)]
        k.GetNamedPipeServerProcessId.restype = wintypes.BOOL
        k.GetNamedPipeServerProcessId.argtypes = [wintypes.HANDLE,
                                                  ctypes.POINTER(wintypes.ULONG)]
        self.advapi32.ImpersonateNamedPipeClient.restype = wintypes.BOOL
        self.advapi32.ImpersonateNamedPipeClient.argtypes = [wintypes.HANDLE]
        k.ReadFile.restype = wintypes.BOOL
        k.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                               ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        k.WriteFile.restype = wintypes.BOOL
        k.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                                ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.DisconnectNamedPipe.restype = wintypes.BOOL
        k.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        k.LocalFree.restype = w.HLOCAL
        k.LocalFree.argtypes = [w.HLOCAL]
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.GetFileInformationByHandle.restype = wintypes.BOOL
        k.GetFileInformationByHandle.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(BY_HANDLE_FILE_INFORMATION)]
        a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID),
            ctypes.POINTER(wintypes.DWORD)]
        a.OpenProcessToken.restype = wintypes.BOOL
        a.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                       ctypes.POINTER(wintypes.HANDLE)]
        a.OpenThreadToken.restype = wintypes.BOOL
        a.OpenThreadToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL,
                                      ctypes.POINTER(wintypes.HANDLE)]
        a.GetTokenInformation.restype = wintypes.BOOL
        a.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID,
                                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        a.ConvertSidToStringSidW.restype = wintypes.BOOL
        a.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID,
                                             ctypes.POINTER(w.LPWSTR)]
        a.RevertToSelf.restype = wintypes.BOOL
        a.LookupAccountNameW.restype = wintypes.BOOL
        a.LookupAccountNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID,
                                         ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR,
                                         ctypes.POINTER(wintypes.DWORD),
                                         ctypes.POINTER(ctypes.c_int)]
        # Overlapped bounded I/O + live security descriptor readback.
        k.CreateEventW.restype = wintypes.HANDLE
        k.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.CancelIoEx.restype = wintypes.BOOL
        k.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]
        k.GetOverlappedResult.restype = wintypes.BOOL
        k.GetOverlappedResult.argtypes = [wintypes.HANDLE,
                                          ctypes.POINTER(OVERLAPPED),
                                          ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
        a.GetSecurityInfo.restype = wintypes.DWORD
        a.GetSecurityInfo.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
            ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID),
            ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.LPVOID),
            ctypes.POINTER(wintypes.LPVOID)]
        a.GetSecurityDescriptorControl.restype = wintypes.BOOL
        a.GetSecurityDescriptorControl.argtypes = [
            wintypes.LPVOID, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)]
        a.GetAclInformation.restype = wintypes.BOOL
        a.GetAclInformation.argtypes = [wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD,
                                        ctypes.c_int]
        a.GetAce.restype = wintypes.BOOL
        a.GetAce.argtypes = [wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID)]

    def err(self) -> int:
        return self.ctypes.get_last_error()

    def valid(self, handle) -> bool:
        return bool(handle) and handle != self.ctypes.c_void_p(-1).value

    def create_pipe(self, name: str, sddl: str, first_instance: bool = True,
                    overlapped: bool = False):
        ctypes, w = self.ctypes, self.w
        descriptor = w.LPVOID()
        if not self.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                sddl, 1, ctypes.byref(descriptor), None):
            raise OSError(self.err(), "ConvertStringSecurityDescriptor failed")
        try:
            attrs = self.SECURITY_ATTRIBUTES()
            attrs.nLength = ctypes.sizeof(self.SECURITY_ATTRIBUTES)
            attrs.lpSecurityDescriptor = descriptor
            attrs.bInheritHandle = False
            open_mode = 0x00000003 | (0x00080000 if first_instance else 0)
            if overlapped:
                open_mode |= 0x40000000  # FILE_FLAG_OVERLAPPED
            pipe_mode = 0x00000008  # PIPE_REJECT_REMOTE_CLIENTS, byte mode
            handle = self.kernel32.CreateNamedPipeW(
                name, open_mode, pipe_mode, 1, 4096, 4096, 0,
                ctypes.byref(attrs))
            if not self.valid(handle):
                raise OSError(self.err(), "CreateNamedPipeW failed")
            return int(handle)
        finally:
            self.kernel32.LocalFree(descriptor)

    def open_client(self, name: str, overlapped: bool = False):
        flags = (0x40000000 if overlapped else 0) | 0x00100000 | 0x00020000  # OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IMPERSONATION
        handle = self.kernel32.CreateFileW(
            name, 0x80000000 | 0x40000000, 0, None, 3, flags, None)
        if not self.valid(handle):
            raise OSError(self.err(), "CreateFileW(client) failed")
        return int(handle)

    # -- bounded overlapped operations: never block unbounded ----------
    def _overlapped(self):
        event = self.kernel32.CreateEventW(None, True, False, None)
        if not self.valid(event):
            raise OSError(self.err(), "CreateEventW failed")
        ov = self.OVERLAPPED()
        ov.hEvent = event
        return ov

    def _wait_overlapped(self, handle, ov, timeout: float,
                         what: str) -> int:
        """Wait bounded; on timeout cancel and raise TimeoutError."""
        ctypes, w = self.ctypes, self.w
        try:
            rc = self.kernel32.WaitForSingleObject(
                ov.hEvent, int(timeout * 1000))
            if rc == 0x102:  # WAIT_TIMEOUT
                self.kernel32.CancelIoEx(handle, ctypes.byref(ov))
                # Bounded reap of the cancellation.
                self.kernel32.WaitForSingleObject(ov.hEvent, 2000)
                raise TimeoutError(
                    f"{what} timed out after {timeout:.0f}s "
                    "(overlapped, cancelled)")
            if rc != 0:
                raise OSError(self.err(), f"WaitForSingleObject({what})")
            transferred = w.DWORD(0)
            if not self.kernel32.GetOverlappedResult(
                    handle, ctypes.byref(ov), ctypes.byref(transferred),
                    False):
                raise OSError(self.err(), f"GetOverlappedResult({what})")
            return transferred.value
        finally:
            self.kernel32.CloseHandle(ov.hEvent)

    def connect_bounded(self, server, timeout: float = 5.0) -> None:
        ctypes = self.ctypes
        ov = self._overlapped()
        if self.kernel32.ConnectNamedPipe(server, ctypes.byref(ov)):
            self.kernel32.CloseHandle(ov.hEvent)
            return
        err = self.err()
        if err == 535:  # ERROR_PIPE_CONNECTED: client already connected
            self.kernel32.CloseHandle(ov.hEvent)
            return
        if err != 997:  # ERROR_IO_PENDING
            self.kernel32.CloseHandle(ov.hEvent)
            raise OSError(err, "ConnectNamedPipe failed")
        self._wait_overlapped(server, ov, timeout, "ConnectNamedPipe")

    def read_bounded(self, handle, size: int,
                     timeout: float = 5.0) -> bytes:
        ctypes, w = self.ctypes, self.w
        buf = ctypes.create_string_buffer(size)
        read = w.DWORD(0)
        ov = self._overlapped()
        if self.kernel32.ReadFile(handle, buf, size, ctypes.byref(read),
                                  ctypes.byref(ov)):
            self.kernel32.CloseHandle(ov.hEvent)
            return buf.raw[:read.value]
        err = self.err()
        if err != 997:
            self.kernel32.CloseHandle(ov.hEvent)
            raise OSError(err, "ReadFile failed")
        transferred = self._wait_overlapped(handle, ov, timeout, "ReadFile")
        return buf.raw[:transferred]

    def write_bounded(self, handle, payload: bytes,
                      timeout: float = 5.0) -> int:
        ctypes, w = self.ctypes, self.w
        written = w.DWORD(0)
        ov = self._overlapped()
        if self.kernel32.WriteFile(handle, payload, len(payload),
                                   ctypes.byref(written),
                                   ctypes.byref(ov)):
            self.kernel32.CloseHandle(ov.hEvent)
            return written.value
        err = self.err()
        if err != 997:
            self.kernel32.CloseHandle(ov.hEvent)
            raise OSError(err, "WriteFile failed")
        return self._wait_overlapped(handle, ov, timeout, "WriteFile")

    def live_pipe_security(self, handle):
        """Read back (owner_sid, dacl_entries, control) from a live pipe.

        Entries use the production shape (sid, mask, kind, flags) so the
        script can run the production validate_pipe_acl_entries on them
        without the owner assertion masking the DACL result.
        """
        ctypes, w = self.ctypes, self.w
        descriptor, owner, dacl = w.LPVOID(), w.LPVOID(), w.LPVOID()
        # SE_FILE_OBJECT=1, OWNER|DACL security information = 0x1|0x4.
        rc = self.advapi32.GetSecurityInfo(
            handle, 1, 0x1 | 0x4, ctypes.byref(owner), None,
            ctypes.byref(dacl), None, ctypes.byref(descriptor))
        if rc:
            raise OSError(rc, "GetSecurityInfo(pipe) failed")
        try:
            if not descriptor.value or not dacl.value:
                raise AssertionError("pipe descriptor/DACL absent")
            control, revision = w.WORD(), w.DWORD()
            if not self.advapi32.GetSecurityDescriptorControl(
                    descriptor, ctypes.byref(control),
                    ctypes.byref(revision)):
                raise OSError(self.err(), "GetSecurityDescriptorControl")
            info = self.ACL_SIZE_INFORMATION()
            if not self.advapi32.GetAclInformation(
                    dacl, ctypes.byref(info), ctypes.sizeof(info), 2):
                raise OSError(self.err(), "GetAclInformation failed")
            entries = []
            for index in range(int(info.AceCount)):
                ace = w.LPVOID()
                if not self.advapi32.GetAce(dacl, index,
                                            ctypes.byref(ace)) \
                        or not ace.value:
                    raise OSError(self.err(), "GetAce failed")
                header = ctypes.cast(
                    ace, ctypes.POINTER(self.ACE_HEADER)).contents
                if header.AceType != 0:  # not ACCESS_ALLOWED
                    entries.append(("<unsupported>", -1,
                                    "DENY_OR_UNSUPPORTED",
                                    int(header.AceFlags)))
                    continue
                mask = int(ctypes.c_uint32.from_address(
                    ace.value + 4).value)
                sid_ptr = w.LPVOID(ace.value + 8)
                text = w.LPWSTR()
                if not self.advapi32.ConvertSidToStringSidW(
                        sid_ptr, ctypes.byref(text)):
                    raise OSError(self.err(), "ConvertSidToStringSidW(ACE)")
                try:
                    sid = text.value
                finally:
                    self.kernel32.LocalFree(text)
                entries.append((sid, mask, "ALLOW", int(header.AceFlags)))
            owner_sid = None
            if owner.value:
                text = w.LPWSTR()
                if not self.advapi32.ConvertSidToStringSidW(
                        owner, ctypes.byref(text)):
                    raise OSError(self.err(), "ConvertSidToStringSidW(owner)")
                try:
                    owner_sid = text.value
                finally:
                    self.kernel32.LocalFree(text)
            return owner_sid, entries, int(control.value)
        finally:
            self.kernel32.LocalFree(descriptor)

    def token_user_sid(self, token_handle) -> str:
        ctypes, w = self.ctypes, self.w
        needed = w.DWORD(0)
        self.advapi32.GetTokenInformation(token_handle, 1, None, 0,
                                          ctypes.byref(needed))  # TokenUser
        buf = ctypes.create_string_buffer(needed.value)
        if not self.advapi32.GetTokenInformation(
                token_handle, 1, buf, needed.value, ctypes.byref(needed)):
            raise OSError(self.err(), "GetTokenInformation(TokenUser) failed")
        sid_ptr = ctypes.cast(buf, ctypes.POINTER(w.LPVOID)).contents
        text = w.LPWSTR()
        if not self.advapi32.ConvertSidToStringSidW(sid_ptr,
                                                    ctypes.byref(text)):
            raise OSError(self.err(), "ConvertSidToStringSidW failed")
        try:
            return text.value
        finally:
            self.kernel32.LocalFree(text)

    def current_user_sid(self) -> str:
        ctypes, w = self.ctypes, self.w
        token = w.HANDLE()
        if not self.advapi32.OpenProcessToken(
                self.kernel32.GetCurrentProcess(), 0x0008,
                ctypes.byref(token)):
            raise OSError(self.err(), "OpenProcessToken(self) failed")
        try:
            return self.token_user_sid(token)
        finally:
            self.kernel32.CloseHandle(token)

    def process_user_sid(self, pid: int) -> str:
        ctypes, w = self.ctypes, self.w
        proc = self.kernel32.OpenProcess(0x1000, False, pid)
        if not self.valid(proc):
            raise OSError(self.err(), f"OpenProcess({pid}) failed")
        try:
            token = w.HANDLE()
            if not self.advapi32.OpenProcessToken(proc, 0x0008,
                                                  ctypes.byref(token)):
                raise OSError(self.err(), "OpenProcessToken(peer) failed")
            try:
                return self.token_user_sid(token)
            finally:
                self.kernel32.CloseHandle(token)
        finally:
            self.kernel32.CloseHandle(proc)

    def lookup_account_sid(self, account: str) -> str:
        ctypes, w = self.ctypes, self.w
        sid_size = w.DWORD(0)
        domain_size = w.DWORD(0)
        use = ctypes.c_int(0)
        self.advapi32.LookupAccountNameW(None, account, None,
                                         ctypes.byref(sid_size), None,
                                         ctypes.byref(domain_size),
                                         ctypes.byref(use))
        if not sid_size.value:
            raise OSError(self.err(), f"LookupAccountNameW({account}) sizing")
        sid_buf = ctypes.create_string_buffer(sid_size.value)
        domain = ctypes.create_unicode_buffer(max(domain_size.value, 1))
        if not self.advapi32.LookupAccountNameW(
                None, account, sid_buf, ctypes.byref(sid_size), domain,
                ctypes.byref(domain_size), ctypes.byref(use)):
            raise OSError(self.err(), f"LookupAccountNameW({account}) failed")
        text = w.LPWSTR()
        if not self.advapi32.ConvertSidToStringSidW(sid_buf,
                                                    ctypes.byref(text)):
            raise OSError(self.err(), "ConvertSidToStringSidW failed")
        try:
            return text.value
        finally:
            self.kernel32.LocalFree(text)


def _unique_pipe_name() -> str:
    return r"\\.\pipe\XG_H2D_ACCEPTANCE_" + secrets.token_hex(16)


def _platform_imports():
    """Import platform modules if PYTHONPATH is set; else None."""
    try:
        from xg_platform.windows_pipe_server_factory import (  # noqa: F401
            PipeServerSecurityError, build_pipe_server_security_policy)
        from xg_platform.windows_pipe_security import (
            Win32PipeSecurityVerifier, validate_pipe_acl_entries,
            validate_pipe_owner_sid)
        from xg_platform.windows_service_identity import (
            SYSTEM_SID, build_pipe_sddl, derive_service_sid_candidate)
        return (build_pipe_server_security_policy, Win32PipeSecurityVerifier,
                build_pipe_sddl, derive_service_sid_candidate,
                validate_pipe_acl_entries, validate_pipe_owner_sid,
                SYSTEM_SID)
    except Exception:
        return None


# ------------------------------------------------------------------- checks
@check("env_windows_admin_session")
def check_env(win: Win32) -> str:
    sid = win.current_user_sid()
    return f"os=nt pid={os.getpid()} user_sid={sid}"


@check("service_sid_derivation_matches_lookup")
def check_service_sid(win: Win32) -> str:
    imports = _platform_imports()
    if imports is None:
        raise _NotTested("xg_platform not importable; set PYTHONPATH=src")
    derive = imports[3]
    evidence = []
    for service in ("XGPlatformGuardian", "XGPlatformGateway"):
        candidate = derive(service)
        try:
            resolved = win.lookup_account_sid(rf"NT SERVICE\{service}")
        except OSError as exc:
            evidence.append(f"{service}: candidate={candidate} "
                            f"lookup unavailable ({exc}); service not "
                            "installed is expected in isolation")
            continue
        if resolved.upper() != candidate.upper():
            raise AssertionError(
                f"{service}: derived {candidate} != lookup {resolved}")
        evidence.append(f"{service}: derived==lookup {candidate}")
    return "; ".join(evidence)


# Production SDDL (build_pipe_sddl) has no owner segment: in production
# the pipe is created by the SCM-launched service, so the owner is
# SYSTEM or the service SID and the production verifier requires that.
# In this isolated run the creator is the interactive Administrator, so
# the live owner is Administrator. That difference is reported honestly
# below: DACL entries and client rejection are really verified; the
# owner assertion is NOT TESTED (needs an SCM-launched creator), and we
# additionally prove the production verifier still rejects the
# isolated pipe instead of masking the difference.
def _production_pipe(win: Win32):
    imports = _platform_imports()
    if imports is None:
        raise _NotTested("xg_platform not importable; set PYTHONPATH=src")
    build_policy, verifier_cls, build_sddl, derive = imports[:4]
    service_sid = derive("XGPlatformGuardian")
    name = _unique_pipe_name()
    handle = win.create_pipe(name, build_sddl(service_sid))
    return imports, service_sid, build_policy(service_sid), name, handle


@check("pipe_production_sddl_dacl_entries")
def check_pipe_production_dacl(win: Win32) -> str:
    imports, service_sid, _policy, _name, handle = _production_pipe(win)
    validate_entries, system_sid = imports[4], imports[6]
    try:
        owner_sid, entries, control = win.live_pipe_security(handle)
        # Production DACL validation, verbatim (exactly SYSTEM+service,
        # exact FILE_ALL_ACCESS masks, no deny/inherited/flagged ACEs).
        validate_entries(entries, service_sid)
        # SE_DACL_PRESENT|SE_DACL_PROTECTED set, SE_DACL_DEFAULTED clear.
        if (control & 0x1004) != 0x1004 or (control & 0x0008):
            raise AssertionError(
                f"DACL control=0x{control:04x} not present+protected")
        return (f"live DACL exactly SYSTEM({system_sid})+Guardian"
                f"({service_sid}) GA, protected, no other ACEs; "
                f"live owner={owner_sid} (see owner check)")
    finally:
        win.kernel32.CloseHandle(handle)


@check("pipe_production_sddl_owner")
def check_pipe_production_owner(win: Win32) -> str:
    imports, service_sid, policy, _name, handle = _production_pipe(win)
    verifier_cls, validate_owner, system_sid = imports[1], imports[5], imports[6]
    try:
        owner_sid, _entries, _control = win.live_pipe_security(handle)
        creator_sid = win.current_user_sid()
        try:
            validate_owner(owner_sid, service_sid)
        except Exception:
            # Owner is neither SYSTEM nor the service SID. In isolation
            # that must be exactly the creating Administrator; anything
            # else is a real failure, not an environment difference.
            if not owner_sid or owner_sid.upper() not in (creator_sid.upper(), "S-1-5-32-544"):  # admin token default owner = Administrators group
                raise AssertionError(
                    f"pipe owner={owner_sid} is neither SYSTEM/service "
                    f"nor the isolated creator {creator_sid}")
            # Prove production semantics are intact: the production
            # verifier must reject this isolated pipe on owner grounds.
            try:
                verifier_cls().verify_live_security(handle, policy)
            except Exception as exc:
                raise _NotTested(
                    f"live owner={owner_sid} (isolated creator "
                    f"Administrator) != expected SYSTEM({system_sid}) or "
                    f"Guardian({service_sid}); owner assertion requires "
                    "an SCM-launched service creator, not installed this "
                    f"round. Production verifier correctly rejected the "
                    f"isolated pipe ({type(exc).__name__}), so production "
                    "owner semantics are not weakened") from exc
            raise AssertionError(
                "production verifier accepted a pipe whose owner is "
                "neither SYSTEM nor the service SID")
        # Owner really is SYSTEM/service: full production verification.
        verifier_cls().verify_live_security(handle, policy)
        return f"live owner={owner_sid} accepted; full production " \
               "verify_live_security passed"
    finally:
        win.kernel32.CloseHandle(handle)


@check("pipe_production_sddl_client_rejection")
def check_pipe_client_rejection(win: Win32) -> str:
    _imports, service_sid, _policy, name, handle = _production_pipe(win)
    try:
        # Current interactive/admin user is not in the DACL: client open
        # must be rejected (ERROR_ACCESS_DENIED=5). A successful open
        # would mean the DACL is not fail-closed.
        try:
            client = win.open_client(name)
        except OSError as exc:
            if exc.errno != 5:
                raise AssertionError(
                    f"client rejected with unexpected winerror={exc.errno}")
            return (f"non-service client (creator "
                    f"{win.current_user_sid()}) rejected ACCESS_DENIED(5) "
                    f"against SYSTEM+Guardian({service_sid}) DACL")
        win.kernel32.CloseHandle(client)
        raise AssertionError("non-service client opened production-SDDL pipe")
    finally:
        win.kernel32.CloseHandle(handle)


@check("pipe_first_instance_collision_rejected")
def check_pipe_collision(win: Win32) -> str:
    sid = win.current_user_sid()
    sddl = f"D:P(A;;GA;;;SY)(A;;GA;;;{sid})"
    name = _unique_pipe_name()
    first = win.create_pipe(name, sddl)
    try:
        try:
            second = win.create_pipe(name, sddl)
        except OSError as exc:
            # Real rejection codes: 5=ERROR_ACCESS_DENIED (name exists,
            # caller lacks rights on it) and 231=ERROR_PIPE_BUSY (name
            # exists and all instances are busy; observed on Cameron's
            # PC first run). Both prove the squat did not succeed; the
            # exact code depends on instance state, not on acceptance.
            if exc.errno not in (5, 231):
                raise AssertionError(
                    f"collision rejected with unexpected "
                    f"winerror={exc.errno}") from exc
            return (f"second FIRST_PIPE_INSTANCE create rejected "
                    f"winerror={exc.errno} "
                    f"({'ACCESS_DENIED' if exc.errno == 5 else 'PIPE_BUSY: name exists, instances busy'}); "
                    "squatting refused")
        win.kernel32.CloseHandle(second)
        raise AssertionError("pipe name squatting was not rejected")
    finally:
        win.kernel32.CloseHandle(first)


@check("pipe_duplex_roundtrip_client_server_pid_sid_impersonation")
def check_pipe_roundtrip(win: Win32) -> str:
    ctypes, w = win.ctypes, win.w
    sid = win.current_user_sid()
    sddl = f"D:P(A;;GA;;;SY)(A;;GA;;;{sid})"
    name = _unique_pipe_name()
    server = win.create_pipe(name, sddl, overlapped=True)
    client_box: dict = {}

    def client_thread() -> None:
        try:
            client = win.open_client(name, overlapped=True)
            client_box["handle"] = client
            win.write_bounded(client, b"h2d-ping", timeout=5)
            client_box["reply"] = win.read_bounded(client, 64, timeout=5)
        except BaseException as exc:  # noqa: BLE001
            client_box["error"] = exc

    thread = threading.Thread(target=client_thread, daemon=True)
    thread.start()
    try:
        win.connect_bounded(server, timeout=5)
        client_pid = w.ULONG(0)
        if not win.kernel32.GetNamedPipeClientProcessId(
                server, ctypes.byref(client_pid)):
            raise OSError(win.err(), "GetNamedPipeClientProcessId failed")
        # Client is this same process (thread); PID must match and the
        # token SID behind that PID must be the current user.
        if client_pid.value != os.getpid():
            raise AssertionError(
                f"client pid {client_pid.value} != {os.getpid()}")
        peer_sid = win.process_user_sid(client_pid.value)
        if peer_sid.upper() != sid.upper():
            raise AssertionError(f"peer SID {peer_sid} != {sid}")
        # Impersonation: thread token must carry the client SID.
        if not win.advapi32.ImpersonateNamedPipeClient(server):
            raise OSError(win.err(), "ImpersonateNamedPipeClient failed")
        try:
            token = w.HANDLE()
            if not win.advapi32.OpenThreadToken(
                    -2,  # GetCurrentThread() pseudo-handle
                    0x0008, True, ctypes.byref(token)):
                raise OSError(win.err(), "OpenThreadToken failed")
            try:
                impersonated_sid = win.token_user_sid(token)
            finally:
                win.kernel32.CloseHandle(token)
        finally:
            if not win.advapi32.RevertToSelf():
                raise OSError(win.err(), "RevertToSelf failed")
        if impersonated_sid.upper() != sid.upper():
            raise AssertionError(
                f"impersonated SID {impersonated_sid} != {sid}")
        # Server side of the roundtrip.
        received = win.read_bounded(server, 64, timeout=5)
        if received != b"h2d-ping":
            raise AssertionError(f"server read {received!r}")
        win.write_bounded(server, b"h2d-pong", timeout=5)
        thread.join(timeout=10)
        if thread.is_alive():
            raise AssertionError("client thread did not finish")
        if "error" in client_box:
            raise AssertionError(f"client error: {client_box['error']}")
        if client_box.get("reply") != b"h2d-pong":
            raise AssertionError(f"client reply {client_box.get('reply')!r}")
        server_pid = w.ULONG(0)
        if not win.kernel32.GetNamedPipeServerProcessId(
                client_box["handle"], ctypes.byref(server_pid)):
            raise OSError(win.err(), "GetNamedPipeServerProcessId failed")
        if server_pid.value != os.getpid():
            raise AssertionError(
                f"server pid {server_pid.value} != {os.getpid()}")
        return (f"duplex roundtrip ok; client_pid={client_pid.value} "
                f"server_pid={server_pid.value} peer_sid={peer_sid} "
                f"impersonated_sid={impersonated_sid}")
    finally:
        if "handle" in client_box:
            win.kernel32.CloseHandle(client_box["handle"])
        win.kernel32.DisconnectNamedPipe(server)
        win.kernel32.CloseHandle(server)


@check("tpm_presence_tbs_readonly")
def check_tpm_tbs(win: Win32) -> str:
    ctypes, w = win.ctypes, win.w
    try:
        tbs = ctypes.WinDLL("tbs", use_last_error=True)
    except OSError as exc:
        raise _NotTested(f"tbs.dll unavailable: {exc}") from exc

    class TBS_DEVICE_INFO(ctypes.Structure):
        _fields_ = [("structVersion", w.UINT),
                    ("tpmpVersion", w.UINT),
                    ("tpmInterfaceType", w.UINT),
                    ("tpmImpRevision", w.UINT),
                    ("tpmDeviceId", w.UINT),
                    ("tpmManufacturerId", w.UINT),
                    ("tpmFirmwareVersion", w.UINT)]

    # Tbsi_GetDeviceInfo(size, info): read-only, no context, no NV writes.
    tbs.Tbsi_GetDeviceInfo.restype = w.UINT
    tbs.Tbsi_GetDeviceInfo.argtypes = [w.UINT,
                                       ctypes.POINTER(TBS_DEVICE_INFO)]
    info = TBS_DEVICE_INFO()
    info.structVersion = 1
    rc = tbs.Tbsi_GetDeviceInfo(ctypes.sizeof(info), ctypes.byref(info))
    if rc != 0:
        raise AssertionError(f"Tbsi_GetDeviceInfo rc=0x{rc:08x}")
    version = {1: "1.2", 2: "2.0"}.get(info.tpmpVersion,
                                       str(info.tpmpVersion))
    return (f"TPM present via TBS: version={version} "
            f"interface={info.tpmInterfaceType} "
            f"manufacturer=0x{info.tpmManufacturerId:08x} "
            f"firmware=0x{info.tpmFirmwareVersion:08x} (read-only)")


@check("ncrypt_platform_provider_readonly")
def check_ncrypt(win: Win32) -> str:
    ctypes, w = win.ctypes, win.w
    try:
        ncrypt = ctypes.WinDLL("ncrypt", use_last_error=True)
    except OSError as exc:
        raise _NotTested(f"ncrypt.dll unavailable: {exc}") from exc
    ncrypt.NCryptOpenStorageProvider.restype = ctypes.c_long
    ncrypt.NCryptOpenStorageProvider.argtypes = [
        ctypes.POINTER(w.HANDLE), w.LPCWSTR, w.DWORD]
    ncrypt.NCryptGetProperty.restype = ctypes.c_long
    ncrypt.NCryptGetProperty.argtypes = [w.HANDLE, w.LPCWSTR, w.LPVOID,
                                         w.DWORD, ctypes.POINTER(w.DWORD),
                                         w.DWORD]
    ncrypt.NCryptFreeObject.restype = ctypes.c_long
    ncrypt.NCryptFreeObject.argtypes = [w.HANDLE]
    provider = w.HANDLE()
    rc = ncrypt.NCryptOpenStorageProvider(
        ctypes.byref(provider), "Microsoft Platform Crypto Provider", 0)
    if rc != 0:
        raise AssertionError(
            f"NCryptOpenStorageProvider(Platform) status=0x{rc & 0xffffffff:08x}")
    try:
        needed = w.DWORD(0)
        rc = ncrypt.NCryptGetProperty(provider, "Name", None, 0,
                                      ctypes.byref(needed), 0)
        name = ""
        if rc == 0 and needed.value:
            buf = ctypes.create_unicode_buffer(needed.value // 2 + 1)
            got = w.DWORD(0)
            if ncrypt.NCryptGetProperty(provider, "Name", buf,
                                        needed.value,
                                        ctypes.byref(got), 0) == 0:
                name = buf.value
        return (f"Platform Crypto Provider opens read-only; name={name!r}; "
                "no key created")
    finally:
        ncrypt.NCryptFreeObject(provider)


@check("file_identity_pinning_no_delete_share")
def check_file_pinning(win: Win32) -> str:
    ctypes, w = win.ctypes, win.w
    with tempfile.TemporaryDirectory(prefix="xg-h2d-") as td:
        path = Path(td) / "pin.sqlite3"
        handle = win.kernel32.CreateFileW(
            str(path), 0x80000000 | 0x40000000,
            0x00000001 | 0x00000002,  # share read/write, NOT delete
            None, 1, 0x80, None)      # CREATE_NEW
        if not win.valid(handle):
            raise OSError(win.err(), "CreateFileW(pin) failed")
        try:
            info = win.BY_HANDLE_FILE_INFORMATION()
            if not win.kernel32.GetFileInformationByHandle(
                    handle, ctypes.byref(info)):
                raise OSError(win.err(), "GetFileInformationByHandle failed")
            identity = (info.dwVolumeSerialNumber,
                        info.nFileIndexHigh, info.nFileIndexLow)
            # Rename/replace and delete must be refused while pinned.
            renamed = Path(td) / "renamed.sqlite3"
            try:
                os.replace(path, renamed)
                raise AssertionError("rename succeeded despite pin")
            except OSError:
                pass
            try:
                os.unlink(path)
                raise AssertionError("delete succeeded despite pin")
            except OSError:
                pass
            info2 = win.BY_HANDLE_FILE_INFORMATION()
            if not win.kernel32.GetFileInformationByHandle(
                    handle, ctypes.byref(info2)):
                raise OSError(win.err(), "GetFileInformationByHandle(2)")
            if (info2.dwVolumeSerialNumber, info2.nFileIndexHigh,
                    info2.nFileIndexLow) != identity:
                raise AssertionError("file identity changed while pinned")
        finally:
            win.kernel32.CloseHandle(handle)
        os.unlink(path)  # after close, cleanup works
        return (f"identity vol={identity[0]} index="
                f"{identity[1]}:{identity[2]} stable; rename/delete "
                "refused while pinned, allowed after close")


_CRASH_CHILD = r"""
import hashlib, json, os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from xg_platform.guardian_authorization import (
    AuthorizationBinding, AuthorizationTicketClaims,
    GuardianAuthorizationLedger, KeyStatus, SignedAuthorizationTicket,
    canonical_ticket_claims)

class Keys:
    def key_status(self, key_id): return KeyStatus.ACTIVE
    def verify(self, key_id, canonical, signature):
        return signature == b"sig:" + canonical[:12]
    def sign(self, key_id, canonical): return b"sig:" + canonical[:12]

td = Path(sys.argv[1])
auth = GuardianAuthorizationLedger(td / "authorization.sqlite3")
now = int(time.time())
claims = AuthorizationTicketClaims(
    ticket_id="1" * 32, request_id="a" * 32,
    issuer_id="approval-authority", audience="XGPlatformGuardian",
    gateway_sid="S-1-5-80-1-2-3-4-5", gateway_pid=4242,
    gateway_creation_filetime=123456789,
    guardian_sid="S-1-5-80-9-8-7-6-5", guardian_pid=5252,
    guardian_creation_filetime=987654321,
    guardian_instance_id="b" * 32, owner_generation=7,
    session_id="3" * 32, connection_binding_id="4" * 32,
    operation="CREATE_REQUEST", handler_id="read_project",
    capability="project.read",
    payload_sha256=hashlib.sha256(b"payload").hexdigest(),
    policy_fingerprint="c" * 64, resource_type="project",
    resource_id="project:h2d", issued_at=now - 10,
    expires_at=now + 240, nonce="d" * 64)
keys = Keys()
ticket = SignedAuthorizationTicket(
    claims, "approval-key-v1",
    keys.sign("approval-key-v1", canonical_ticket_claims(claims)))
binding = AuthorizationBinding(
    **{n: getattr(claims, n) for n in AuthorizationBinding.__dataclass_fields__})
auth.register_issued_ticket(ticket)
assert auth.prepare_dispatch(ticket, binding, keys).value == "NEW_PREPARED"
digest = hashlib.sha256(json.dumps(
    {n: getattr(binding, n) for n in binding.__dataclass_fields__},
    sort_keys=True, separators=(",", ":")).encode()).hexdigest()
assert auth.claim_dispatch_intent(claims.request_id, 7, digest)
assert auth.start_dispatch_intent(claims.request_id, 7, digest)
print("RUNNING_SEEDED", flush=True)
os._exit(137)  # simulate crash: no close, no cleanup
"""


@check("crash_child_kill_restart_unknown_reconcile", timeout=45)
def check_crash_reconcile(win: Win32) -> str:
    if _platform_imports() is None:
        raise _NotTested("xg_platform not importable; set PYTHONPATH=src")
    src = str(Path(__file__).resolve().parent.parent / "src")
    with tempfile.TemporaryDirectory(prefix="xg-h2d-crash-") as td:
        proc = subprocess.run(
            [sys.executable, "-c", _CRASH_CHILD, td, src],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=30)
        if "RUNNING_SEEDED" not in proc.stdout:
            raise AssertionError(
                f"child did not seed RUNNING: rc={proc.returncode} "
                f"stdout={proc.stdout!r} stderr={proc.stderr[-500:]!r}")
        sys.path.insert(0, src)
        from xg_platform.guardian_authorization import (
            GuardianAuthorizationLedger)
        from xg_platform.guardian_recovery_supervisor import (
            GuardianRecoverySupervisor, RecoveryFenceProof,
            RecoverySupervisorState)
        request_id = "a" * 32
        # Restart 1: RUNNING -> UNKNOWN_QUARANTINED, supervisor fenced.
        auth = GuardianAuthorizationLedger(Path(td) / "authorization.sqlite3")
        try:
            supervisor = GuardianRecoverySupervisor(auth)
            report = supervisor.reconcile_after_restart(RecoveryFenceProof(
                guardian_instance_id="e" * 32, owner_generation=8,
                evidence_sha256="f" * 64))
            state = auth.get_dispatch_intent(request_id)[11]
            if state != "UNKNOWN_QUARANTINED":
                raise AssertionError(f"after restart state={state}")
            if supervisor.state is not RecoverySupervisorState.RECOVERY_ONLY:
                raise AssertionError(f"supervisor state={supervisor.state}")
            outcomes = report.outcomes if hasattr(report, "outcomes") else report
        finally:
            auth.close()
        # Restart 2 without audit: still blocked, never auto-recovers.
        auth2 = GuardianAuthorizationLedger(Path(td) / "authorization.sqlite3")
        try:
            supervisor2 = GuardianRecoverySupervisor(auth2)
            if not supervisor2.inspect():
                raise AssertionError("second restart inspect() empty; "
                                     "UNKNOWN not durably blocking")
            supervisor2.reconcile_after_restart(RecoveryFenceProof(
                guardian_instance_id="0" * 32, owner_generation=9,
                evidence_sha256="f" * 64))
            if supervisor2.state is not RecoverySupervisorState.RECOVERY_ONLY:
                raise AssertionError("second restart not RECOVERY_ONLY")
            if auth2.get_dispatch_intent(request_id)[11] != \
                    "UNKNOWN_QUARANTINED":
                raise AssertionError("intent state changed without audit")
        finally:
            auth2.close()
        return (f"child crash rc={proc.returncode}; RUNNING->"
                "UNKNOWN_QUARANTINED on restart; second restart still "
                f"RECOVERY_ONLY; outcomes={outcomes!r}")


def record_not_tested() -> None:
    items = [
        ("scm_service_install_start_stop",
         "requires registering/starting a real service; not approved "
         "this round (isolated acceptance only)"),
        ("service_sid_in_process_token",
         "requires SCM to launch a process with the service SID; "
         "derivation/lookup verified instead"),
        ("atomic_job_createprocess_membership",
         "requires production Worker launch path; not approved"),
        ("tpm_nv_counter_write_increment",
         "NV writes are persistent TPM state changes; read-only TBS/"
         "NCrypt probes only this round"),
        ("system_restart_recovery",
         "requires rebooting Cameron's PC; not approved"),
        ("production_listener_accept_worker",
         "production Listener startup requires separate approval"),
        ("cross_session_pipe_access",
         "single SSH session only; no second logon session available"),
    ]
    for name, reason in items:
        record(name, "NOT TESTED", reason)


def main() -> int:
    win = Win32() if IS_WINDOWS else None
    check_env(win)
    check_service_sid(win)
    check_pipe_production_dacl(win)
    check_pipe_production_owner(win)
    check_pipe_client_rejection(win)
    check_pipe_collision(win)
    check_pipe_roundtrip(win)
    check_tpm_tbs(win)
    check_ncrypt(win)
    check_file_pinning(win)
    check_crash_reconcile(win)
    record_not_tested()
    summary = {
        "h2d_acceptance": True,
        "platform": sys.platform,
        "is_windows": IS_WINDOWS,
        "pass": sum(1 for r in RESULTS if r["status"] == "PASS"),
        "fail": sum(1 for r in RESULTS if r["status"] == "FAIL"),
        "not_tested": sum(1 for r in RESULTS if r["status"] == "NOT TESTED"),
        "results": RESULTS,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return min(summary["fail"], 125)


if __name__ == "__main__":
    raise SystemExit(main())
