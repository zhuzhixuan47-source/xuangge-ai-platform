"""Offline-first Windows service identity primitives for ToolGateway.

Importing this module performs no Windows API calls and never installs/starts a
service or creates a pipe. Runtime operations are explicit and fail closed.
"""
from __future__ import annotations

import hashlib
import os
import re
import struct
from dataclasses import dataclass
from typing import Protocol, Iterable

SERVICE_NAME = "XGPlatformGateway"
SERVICE_ACCOUNT = rf"NT SERVICE\{SERVICE_NAME}"
GUARDIAN_SERVICE_NAME = "XGPlatformGuardian"
GUARDIAN_SERVICE_ACCOUNT = rf"NT SERVICE\{GUARDIAN_SERVICE_NAME}"
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_DUPLICATE = 0x0002
SECURITY_IMPERSONATION = 2
TOKEN_IMPERSONATION = 2
SYSTEM_SID = "S-1-5-18"
BUILTIN_ADMINISTRATORS_SID = "S-1-5-32-544"
SERVICE_BINARY_WRITE_ALLOWLIST = frozenset({SYSTEM_SID, BUILTIN_ADMINISTRATORS_SID})

# CreateMutexExW gets owner lifecycle rights plus READ_CONTROL so the same
# handle can verify the kernel object's live DACL before it is trusted.
MUTEX_SYNCHRONIZE = 0x00100000
MUTEX_MODIFY_STATE = 0x00000001
READ_CONTROL = 0x00020000
GUARDIAN_MUTEX_ACCESS = MUTEX_SYNCHRONIZE | MUTEX_MODIFY_STATE | READ_CONTROL


class ServiceIdentityError(RuntimeError):
    """The Windows service identity could not be established safely."""


_SERVICE_SID_RE = re.compile(r"^S-1-5-80-(?:0|[1-9][0-9]{0,9})-(?:0|[1-9][0-9]{0,9})-(?:0|[1-9][0-9]{0,9})-(?:0|[1-9][0-9]{0,9})-(?:0|[1-9][0-9]{0,9})$", re.IGNORECASE)
_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,256}$")


def derive_service_sid_candidate(service_name: str) -> str:
    """Derive a candidate NT SERVICE SID without querying or changing Windows.

    This follows MS-LSAT's service-name mapping: uppercase UTF-16, SHA-1,
    then five unsigned 32-bit subauthorities. It is a deterministic candidate,
    NOT proof that a service is installed, enabled for a service SID, or present
    in a process token. The narrow ASCII grammar avoids Unicode case-mapping
    differences for this platform's pinned service names.
    """
    if not isinstance(service_name, str) or not _SERVICE_NAME_RE.fullmatch(service_name):
        raise ServiceIdentityError("service name must be 1..256 ASCII letters, digits, dot, underscore, or hyphen")
    digest = hashlib.sha1(service_name.upper().encode("utf-16le")).digest()
    subauthorities = struct.unpack("<5I", digest)
    candidate = "S-1-5-80-" + "-".join(str(value) for value in subauthorities)
    return validate_service_sid(candidate)


def validate_service_sid(service_sid: str) -> str:
    if not isinstance(service_sid, str) or not _SERVICE_SID_RE.fullmatch(service_sid):
        raise ServiceIdentityError("invalid Windows service SID")
    try:
        subauthorities = [int(value) for value in service_sid.split("-")[4:]]
    except (TypeError, ValueError):
        raise ServiceIdentityError("invalid Windows service SID") from None
    if len(subauthorities) != 5 or any(value > 0xFFFFFFFF for value in subauthorities):
        raise ServiceIdentityError("invalid Windows service SID")
    return service_sid.upper()


def build_pipe_sddl(service_sid: str) -> str:
    """Protected DACL: only the service SID and LocalSystem receive full access."""
    sid = validate_service_sid(service_sid)
    return f"D:P(A;;GA;;;SY)(A;;GA;;;{sid})"


def build_guardian_mutex_sddl(service_sid: str) -> str:
    """Protected DACL for the Guardian mutex; no inherited or broad principals.

    The native creator must use CreateMutexExW with GUARDIAN_MUTEX_ACCESS,
    because CreateMutexW requests MUTEX_ALL_ACCESS and would not honor this
    deliberately narrow access mask.
    """
    sid = validate_service_sid(service_sid)
    mask = f"0x{GUARDIAN_MUTEX_ACCESS:08X}"
    return f"D:P(A;;{mask};;;SY)(A;;{mask};;;{sid})"


def validate_guardian_mutex_acl_entries(entries: Iterable[tuple[str, int, str, int]],
                                        expected_service_sid: str) -> frozenset[str]:
    """Fail-closed validation of a parsed mutex DACL snapshot.

    Each entry is (trustee SID, access mask, ACE kind, ACE flags). Only two
    explicit allow ACEs are accepted: LocalSystem and the pinned service SID.
    Deny ACEs, inherited ACEs, extra rights, duplicate trustees and broad groups
    are rejected. This validates a parsed snapshot; it is not itself a Win32
    GetSecurityInfo implementation.
    """
    expected_sid = validate_service_sid(expected_service_sid)
    try:
        values = tuple(entries)
    except TypeError as exc:
        raise ServiceIdentityError("mutex DACL snapshot is invalid") from exc
    if len(values) != 2:
        raise ServiceIdentityError("mutex DACL must contain exactly two explicit ACEs")
    seen: set[str] = set()
    for entry in values:
        if not isinstance(entry, tuple) or len(entry) != 4:
            raise ServiceIdentityError("mutex DACL ACE shape is invalid")
        sid, mask, ace_kind, flags = entry
        if not isinstance(sid, str) or not sid:
            raise ServiceIdentityError("mutex DACL trustee SID is invalid")
        if type(mask) is not int or mask != GUARDIAN_MUTEX_ACCESS:
            raise ServiceIdentityError("mutex DACL contains missing or excessive rights")
        if ace_kind != "ALLOW" or type(flags) is not int or flags != 0:
            raise ServiceIdentityError("mutex DACL contains deny, inherited, or flagged ACE")
        if sid in seen:
            raise ServiceIdentityError("mutex DACL contains duplicate trustees")
        seen.add(sid)
    expected = {SYSTEM_SID, expected_sid}
    if seen != expected:
        raise ServiceIdentityError("mutex DACL must grant only SYSTEM and the exact pinned service SID")
    return frozenset(seen)


def validate_guardian_mutex_owner_sid(owner_sid: str, expected_service_sid: str) -> str:
    """Only SYSTEM or the pinned service SID may own and rewrite the mutex DACL."""
    expected = validate_service_sid(expected_service_sid)
    if not isinstance(owner_sid, str):
        raise ServiceIdentityError("Guardian mutex owner SID is missing or malformed")
    normalized = owner_sid.upper()
    if normalized not in {SYSTEM_SID, expected}:
        raise ServiceIdentityError("Guardian mutex owner is not SYSTEM or the pinned service SID")
    return normalized


def assert_expected_peer_pid(actual_pid: int, expected_pid: int) -> None:
    if (isinstance(actual_pid, bool) or isinstance(expected_pid, bool)
            or not isinstance(actual_pid, int) or not isinstance(expected_pid, int)
            or actual_pid <= 0 or expected_pid <= 0 or actual_pid != expected_pid):
        raise ServiceIdentityError("IPC peer PID does not match the process created for this session")


class ServiceAclApi(Protocol):
    def get_write_principals(self, path: str) -> Iterable[str]: ...


def validate_service_binary_write_acl(write_principals: Iterable[str]) -> frozenset[str]:
    """Validate an ACL snapshot: only SYSTEM and Administrators may write the image."""
    try:
        principals = frozenset(write_principals)
    except TypeError as exc:
        raise ServiceIdentityError("service binary ACL snapshot is invalid") from exc
    if not principals or not all(isinstance(sid, str) for sid in principals):
        raise ServiceIdentityError("service binary ACL snapshot is empty or malformed")
    if not SERVICE_BINARY_WRITE_ALLOWLIST.issuperset(principals):
        raise ServiceIdentityError("service binary is writable by an untrusted principal")
    if not SERVICE_BINARY_WRITE_ALLOWLIST.issubset(principals):
        raise ServiceIdentityError("service binary ACL must preserve SYSTEM and Administrators maintenance access")
    return principals


def assert_service_binary_acl(path: str, api: ServiceAclApi) -> frozenset[str]:
    if not isinstance(path, str) or not path.strip():
        raise ServiceIdentityError("service binary path is required")
    try:
        principals = api.get_write_principals(path)
    except Exception as exc:
        raise ServiceIdentityError("service binary ACL could not be verified") from exc
    return validate_service_binary_write_acl(principals)


class IdentityApi(Protocol):
    def resolve_account_sid(self, account_name: str) -> str: ...
    def process_has_sid(self, process_id: int, sid: str) -> bool: ...


class _Win32IdentityApi:
    """Small, explicit Win32 adapter. Instantiated only by an explicit call."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise ServiceIdentityError("Windows service identity checks require Windows")
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        self.wintypes = wintypes
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32.LookupAccountNameW.restype = wintypes.BOOL
        self.advapi32.LookupAccountNameW.argtypes = [
            wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPVOID,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ]
        self.advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        self.advapi32.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
        self.advapi32.CheckTokenMembership.restype = wintypes.BOOL
        self.advapi32.CheckTokenMembership.argtypes = [wintypes.HANDLE, wintypes.LPVOID, ctypes.POINTER(wintypes.BOOL)]
        self.advapi32.OpenProcessToken.restype = wintypes.BOOL
        self.advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        self.advapi32.DuplicateTokenEx.restype = wintypes.BOOL
        self.advapi32.DuplicateTokenEx.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, ctypes.c_int, ctypes.c_int, ctypes.POINTER(wintypes.HANDLE)]
        self.kernel32.OpenProcess.restype = wintypes.HANDLE
        self.kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel32.CloseHandle.restype = wintypes.BOOL
        self.kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel32.LocalFree.restype = wintypes.HLOCAL
        self.kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
        self.advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
        self.advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.LPVOID)]

    def _winerror(self, operation: str) -> ServiceIdentityError:
        return ServiceIdentityError(f"Windows identity operation failed: {operation} (winerror={self.ctypes.get_last_error()})")

    def resolve_account_sid(self, account_name: str) -> str:
        sid_size = self.wintypes.DWORD(0)
        domain_size = self.wintypes.DWORD(0)
        sid_use = self.wintypes.DWORD(0)
        self.advapi32.LookupAccountNameW(None, account_name, None, self.ctypes.byref(sid_size), None, self.ctypes.byref(domain_size), self.ctypes.byref(sid_use))
        sid_buffer = self.ctypes.create_string_buffer(sid_size.value)
        domain_buffer = self.ctypes.create_unicode_buffer(max(domain_size.value, 1))
        if not self.advapi32.LookupAccountNameW(None, account_name, sid_buffer, self.ctypes.byref(sid_size), domain_buffer, self.ctypes.byref(domain_size), self.ctypes.byref(sid_use)):
            raise self._winerror("LookupAccountNameW")
        sid_text = self.wintypes.LPWSTR()
        if not self.advapi32.ConvertSidToStringSidW(sid_buffer, self.ctypes.byref(sid_text)):
            raise self._winerror("ConvertSidToStringSidW")
        try:
            return validate_service_sid(sid_text.value)
        finally:
            if self.kernel32.LocalFree(sid_text):
                raise ServiceIdentityError("LocalFree failed while releasing resolved service SID")

    def process_has_sid(self, process_id: int, sid: str) -> bool:
        validate_service_sid(sid)
        process = self.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, process_id)
        if not process:
            raise self._winerror("OpenProcess")
        token = self.wintypes.HANDLE()
        token_open = False
        impersonation_token = self.wintypes.HANDLE()
        impersonation_token_open = False
        sid_pointer = self.wintypes.LPVOID()
        try:
            if not self.advapi32.OpenProcessToken(process, TOKEN_QUERY | TOKEN_DUPLICATE, self.ctypes.byref(token)):
                raise self._winerror("OpenProcessToken")
            token_open = True
            if not self.advapi32.DuplicateTokenEx(token, TOKEN_QUERY, None, SECURITY_IMPERSONATION, TOKEN_IMPERSONATION, self.ctypes.byref(impersonation_token)):
                raise self._winerror("DuplicateTokenEx")
            impersonation_token_open = True
            if not self.advapi32.ConvertStringSidToSidW(sid, self.ctypes.byref(sid_pointer)):
                raise self._winerror("ConvertStringSidToSidW")
            member = self.wintypes.BOOL(False)
            if not self.advapi32.CheckTokenMembership(impersonation_token, sid_pointer, self.ctypes.byref(member)):
                raise self._winerror("CheckTokenMembership")
            return bool(member.value)
        finally:
            if sid_pointer:
                if self.kernel32.LocalFree(sid_pointer):
                    raise ServiceIdentityError("LocalFree failed while releasing SID buffer")
            if impersonation_token_open and not self.kernel32.CloseHandle(impersonation_token):
                raise ServiceIdentityError("CloseHandle failed while releasing impersonation token")
            if token_open and not self.kernel32.CloseHandle(token):
                raise ServiceIdentityError("CloseHandle failed while releasing process token")
            if not self.kernel32.CloseHandle(process):
                raise ServiceIdentityError("CloseHandle failed while releasing process handle")


@dataclass(frozen=True)
class GuardianServiceIdentity:
    """Pinned identity of the OS-resource-owning Guardian Windows service."""
    service_name: str = GUARDIAN_SERVICE_NAME
    account_name: str = GUARDIAN_SERVICE_ACCOUNT

    def __post_init__(self) -> None:
        if self.service_name != GUARDIAN_SERVICE_NAME or self.account_name != GUARDIAN_SERVICE_ACCOUNT:
            raise ServiceIdentityError("Guardian identity must match the pinned XGPlatformGuardian service")

    def derive_sid_candidate(self) -> str:
        return derive_service_sid_candidate(self.service_name)

    def resolve_sid(self, api: IdentityApi | None = None) -> str:
        adapter = api if api is not None else _Win32IdentityApi()
        return validate_service_sid(adapter.resolve_account_sid(self.account_name))

    def assert_process_is_service(self, process_id: int, service_sid: str,
                                  api: IdentityApi | None = None) -> None:
        if isinstance(process_id, bool) or not isinstance(process_id, int) or process_id <= 0:
            raise ServiceIdentityError("invalid process ID")
        sid = validate_service_sid(service_sid)
        adapter = api if api is not None else _Win32IdentityApi()
        if not adapter.process_has_sid(process_id, sid):
            raise ServiceIdentityError("process token does not contain the required Guardian service SID")


@dataclass(frozen=True)
class ServiceIdentity:
    service_name: str = SERVICE_NAME
    account_name: str = SERVICE_ACCOUNT

    def __post_init__(self) -> None:
        if self.service_name != SERVICE_NAME or self.account_name != SERVICE_ACCOUNT:
            raise ServiceIdentityError("service identity must match the pinned platform service")

    def derive_sid_candidate(self) -> str:
        return derive_service_sid_candidate(self.service_name)

    def resolve_sid(self, api: IdentityApi | None = None) -> str:
        adapter = api if api is not None else _Win32IdentityApi()
        return validate_service_sid(adapter.resolve_account_sid(self.account_name))

    def assert_process_is_service(self, process_id: int, service_sid: str, api: IdentityApi | None = None) -> None:
        if isinstance(process_id, bool) or not isinstance(process_id, int) or process_id <= 0:
            raise ServiceIdentityError("invalid process ID")
        sid = validate_service_sid(service_sid)
        adapter = api if api is not None else _Win32IdentityApi()
        if not adapter.process_has_sid(process_id, sid):
            raise ServiceIdentityError("process token does not contain the required service SID")

    def assert_gateway_pipe_peer(self, pipe_server_pid: int, expected_gateway_pid: int, service_sid: str, api: IdentityApi | None = None) -> None:
        assert_expected_peer_pid(pipe_server_pid, expected_gateway_pid)
        self.assert_process_is_service(pipe_server_pid, service_sid, api)

    @staticmethod
    def assert_worker_pipe_peer(pipe_client_pid: int, expected_worker_pid: int) -> None:
        assert_expected_peer_pid(pipe_client_pid, expected_worker_pid)
