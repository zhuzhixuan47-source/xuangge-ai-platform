"""Narrow Win32 adapters for Guardian mutex ownership and process identity.

This module does not install/start a service, create workers/pipes, provision TPM,
or grant privileges. Production use remains opt-in at the composition boundary.
"""
from __future__ import annotations

import ctypes
import os
import re
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from .guardian_tpm_anchor import ObserverDisposition
from .windows_mutex_security import (
    GuardianMutexSecurityPolicy, validate_guardian_mutex_security_policy,
)


WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
WAIT_FAILED = 0xFFFFFFFF
SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_INVALID_PARAMETER = 87
ERROR_ALREADY_EXISTS = 183
SE_KERNEL_OBJECT = 6
OWNER_SECURITY_INFORMATION = 0x00000001
DACL_SECURITY_INFORMATION = 0x00000004
SE_DACL_PRESENT = 0x0004
SE_DACL_PROTECTED = 0x1000
SE_DACL_DEFAULTED = 0x0008
ACCESS_ALLOWED_ACE_TYPE = 0x00
ACL_SIZE_INFORMATION_CLASS = 2


class WindowsGuardianFenceError(RuntimeError):
    pass


class MutexAcquireTimeout(WindowsGuardianFenceError):
    pass


class MutexOwnershipLost(WindowsGuardianFenceError):
    pass


class MutexApi(Protocol):
    def create_mutex(self, name: str) -> int: ...
    def wait(self, handle: int, timeout_ms: int) -> int: ...
    def release(self, handle: int) -> bool: ...
    def close(self, handle: int) -> bool: ...
    def current_thread_id(self) -> int: ...


@dataclass(frozen=True)
class _ReconciliationBinding:
    """One-acquisition dependency pair; ordinary callers cannot replace it."""

    observer_query: object | None
    owner_store_reader: object | None


class WindowsGlobalMutexGuard:
    """Thread-affine owner for one named Global mutex handle.

    WAIT_ABANDONED means the mutex was acquired, but callers MUST reconcile the
    persisted prior process identity before allowing any owner operation.
    A failed ReleaseMutex permanently poisons this guard and retains its handle.
    """

    __slots__ = (
        "_api", "_name", "_handle", "_owner_thread_id", "_owner_thread",
        "_abandoned", "_reconciliation_binding", "_released", "_poisoned",
        "_closed", "_reconciled",
    )

    def __setattr__(self, name: str, value: object) -> None:
        # Every slot is write-once to ordinary callers. In particular, security
        # state (reconciled/poisoned/thread identity/released/closed) must never
        # be writable through normal attribute assignment after construction.
        if hasattr(self, name):
            raise AttributeError(f"Guard field {name!r} is immutable after construction")
        object.__setattr__(self, name, value)

    _registry_lock = threading.RLock()
    _registry: dict[str, object] = {}

    def __init__(self, api: MutexApi, handle: int, owner_thread_id: int,
                 *, name: str, abandoned: bool = False,
                 reconciliation_binding: _ReconciliationBinding) -> None:
        if type(handle) is not int or handle <= 0 or type(owner_thread_id) is not int or owner_thread_id <= 0:
            raise ValueError("invalid mutex acquisition")
        self._api = api
        self._name = name
        self._handle = handle
        self._owner_thread_id = owner_thread_id
        # Keep the original Python Thread object, not just the recyclable Win32 DWORD.
        self._owner_thread = threading.current_thread()
        self._abandoned = bool(abandoned)
        # A frozen, slotted binding prevents ordinary post-acquire dependency swaps.
        # This is an in-process integrity boundary, not protection from arbitrary
        # hostile Python code using object.__setattr__ or native memory access.
        self._reconciliation_binding = reconciliation_binding
        object.__setattr__(self, "_released", False)
        object.__setattr__(self, "_poisoned", False)
        object.__setattr__(self, "_closed", False)
        self._reconciled = not abandoned

    @classmethod
    def acquire(cls, name: str, *, timeout_ms: int = 0,
                api: MutexApi | None = None,
                reconciliation_observer: object | None = None,
                owner_store: object | None = None,
                security_policy: GuardianMutexSecurityPolicy | None = None) -> "WindowsGlobalMutexGuard":
        if not isinstance(name, str) or not name.startswith("Global\\") or "\x00" in name or len(name) > 240:
            raise ValueError("mutex name must be a bounded Global namespace name")
        if type(timeout_ms) is not int or not 0 <= timeout_ms <= 0xFFFFFFFE:
            raise ValueError("timeout_ms is invalid")
        if security_policy is not None:
            try:
                validate_guardian_mutex_security_policy(security_policy)
            except Exception as exc:
                raise WindowsGuardianFenceError("invalid Guardian mutex DACL policy") from exc
        if api is None:
            if os.name != "nt":
                raise WindowsGuardianFenceError("Win32 mutex is unavailable on this platform")
            if security_policy is None:
                raise WindowsGuardianFenceError("native Global mutex acquisition requires an explicit Service SID DACL policy")
            api = _CtypesMutexApi()
        if getattr(api, "requires_security_policy", False) and security_policy is None:
            raise WindowsGuardianFenceError("native Global mutex acquisition requires an explicit Service SID DACL policy")
        # Capture bound method objects before acquiring a native mutex handle.
        # Later instance/class monkey-patching cannot swap the callable used by
        # this acquisition. The callback implementations themselves remain part
        # of the trusted in-process composition boundary.
        reconciliation_binding = _ReconciliationBinding(
            observer_query=getattr(reconciliation_observer, "query", None),
            owner_store_reader=getattr(owner_store, "get_owner_record", None),
        )
        key = name.casefold()
        with cls._registry_lock:
            if key in cls._registry:
                raise WindowsGuardianFenceError("a process-local guard for this Global mutex already exists")
            cls._registry[key] = "ACQUIRING"
        handle = 0
        acquired = False
        try:
            secure_create = getattr(api, "create_mutex_secure", None)
            requires_secure = bool(getattr(api, "requires_security_policy", False))
            if requires_secure and not callable(secure_create):
                raise WindowsGuardianFenceError("native mutex API lacks the required secure CreateMutexExW path")
            if security_policy is not None and not callable(secure_create):
                raise WindowsGuardianFenceError("a DACL policy cannot be used with an unsecured mutex API")
            if callable(secure_create):
                if security_policy is None:
                    raise WindowsGuardianFenceError("secure mutex API requires a Service SID DACL policy")
                handle = secure_create(name, security_policy)
            else:
                handle = api.create_mutex(name)
            if type(handle) is not int or handle <= 0:
                raise WindowsGuardianFenceError("CreateMutexW failed")
            result = api.wait(handle, timeout_ms)
            if result == WAIT_TIMEOUT:
                raise MutexAcquireTimeout("Global mutex acquisition timed out")
            if result == WAIT_FAILED:
                raise WindowsGuardianFenceError("WaitForSingleObject failed")
            if result not in (WAIT_OBJECT_0, WAIT_ABANDONED):
                raise WindowsGuardianFenceError("unexpected mutex wait result")
            acquired = True
            try:
                thread_id = api.current_thread_id()
            except Exception as exc:
                with cls._registry_lock:
                    cls._registry[key] = ("ACQUIRED_IDENTITY_UNKNOWN", api, handle)
                raise WindowsGuardianFenceError("mutex acquired but thread identity query failed; handle quarantined") from exc
            if type(thread_id) is not int or not 0 < thread_id <= 0xFFFFFFFF:
                with cls._registry_lock:
                    cls._registry[key] = ("ACQUIRED_IDENTITY_INVALID", api, handle)
                raise WindowsGuardianFenceError("mutex acquired but thread identity is invalid; handle quarantined")
            guard = cls(api, handle, thread_id, name=name, abandoned=(result == WAIT_ABANDONED),
                        reconciliation_binding=reconciliation_binding)
            with cls._registry_lock:
                cls._registry[key] = guard
            return guard
        except Exception:
            if not acquired:
                close_ok = False
                if handle:
                    try:
                        close_ok = api.close(handle) is True
                    except Exception:
                        close_ok = False
                with cls._registry_lock:
                    if close_ok or not handle:
                        cls._registry.pop(key, None)
                    else:
                        cls._registry[key] = ("UNOWNED_HANDLE_CLOSE_FAILED", api, handle)
            raise

    @property
    def was_abandoned(self) -> bool:
        return self._abandoned

    @property
    def released(self) -> bool:
        return self._released

    @property
    def poisoned(self) -> bool:
        return self._poisoned

    def assert_mutex_held_by_current_thread(self) -> None:
        if self._poisoned or self._released or self._closed:
            raise MutexOwnershipLost("mutex guard is fenced or released")
        if threading.current_thread() is not self._owner_thread or not self._owner_thread.is_alive():
            object.__setattr__(self, "_poisoned", True)
            raise MutexOwnershipLost("original owner thread instance is no longer active; guard permanently poisoned")
        try:
            current = self._api.current_thread_id()
        except Exception as exc:
            object.__setattr__(self, "_poisoned", True)
            raise MutexOwnershipLost("current thread identity query failed; owner operations are fenced") from exc
        if type(current) is not int or current != self._owner_thread_id:
            object.__setattr__(self, "_poisoned", True)
            raise MutexOwnershipLost("Global mutex owner thread identity changed; guard permanently poisoned")

    def reconcile_with_observer(self) -> ObserverDisposition:
        """Query the trusted observer from this guard; never accept a caller enum.

        The prior identity is read here from the injected durable Owner Store,
        not accepted as caller-supplied PID/instance arguments. The query is bound
        to this live Guard/acquisition and that complete persisted identity.
        MATCH/UNKNOWN leave it fenced and retryable.
        """
        self.assert_mutex_held_by_current_thread()
        if not self._abandoned:
            raise MutexOwnershipLost("reconciliation is only valid for an abandoned acquisition")
        binding = self._reconciliation_binding
        read_owner = binding.owner_store_reader
        query = binding.observer_query
        if not callable(read_owner) or not callable(query):
            raise MutexOwnershipLost("durable owner store and trusted process observer are required")
        prior = read_owner()
        if (prior is None or prior.state not in {"ACTIVE", "RELEASE_INTENT"}
                or type(prior.pid) is not int or prior.pid <= 0
                or type(prior.process_creation_filetime) is not int
                or not isinstance(prior.owner_instance_id, str)
                or not isinstance(prior.guardian_instance_id, str)):
            raise MutexOwnershipLost("durable prior owner identity is absent or invalid")
        disposition = query(pid=prior.pid,
                            process_creation_filetime=prior.process_creation_filetime,
                            owner_instance_id=prior.owner_instance_id,
                            guardian_instance_id=prior.guardian_instance_id)
        if type(disposition) is not ObserverDisposition:
            raise MutexOwnershipLost("observer returned an untyped identity result")
        if disposition in {ObserverDisposition.NOT_FOUND, ObserverDisposition.PID_REUSED}:
            object.__setattr__(self, "_reconciled", True)
        else:
            object.__setattr__(self, "_reconciled", False)
        return disposition

    def assert_owned_by_current_thread(self) -> None:
        self.assert_mutex_held_by_current_thread()
        if not self._reconciled:
            raise MutexOwnershipLost("abandoned mutex remains fenced until prior owner reconciliation completes")

    def release(self) -> None:
        self.assert_owned_by_current_thread()
        try:
            released = self._api.release(self._handle)
        except Exception as exc:
            object.__setattr__(self, "_poisoned", True)
            raise MutexOwnershipLost("ReleaseMutex raised; owner operations are permanently fenced") from exc
        if released is not True:
            object.__setattr__(self, "_poisoned", True)
            raise MutexOwnershipLost("ReleaseMutex failed; owner operations are permanently fenced")
        object.__setattr__(self, "_released", True)
        try:
            closed = self._api.close(self._handle)
        except Exception as exc:
            object.__setattr__(self, "_poisoned", True)
            raise WindowsGuardianFenceError("mutex was released but handle close raised") from exc
        if closed is not True:
            object.__setattr__(self, "_poisoned", True)
            raise WindowsGuardianFenceError("mutex was released but its handle could not be closed")
        object.__setattr__(self, "_closed", True)
        with self._registry_lock:
            if self._registry.get(self._name.casefold()) is self:
                self._registry.pop(self._name.casefold(), None)

    def retry_close_after_release(self) -> None:
        """Retry CloseHandle after ReleaseMutex succeeded but handle cleanup failed.

        This never retries ReleaseMutex and never reopens owner operations. The
        original Python owner thread must perform the cleanup retry. A successful
        retry clears the process-local registry entry; the guard remains poisoned
        because its ownership lifecycle has already terminated.
        """
        if not self._released:
            raise MutexOwnershipLost("cannot close a mutex handle while ownership may still be held")
        if self._closed:
            return
        if threading.current_thread() is not self._owner_thread or not self._owner_thread.is_alive():
            raise MutexOwnershipLost("only the original live owner thread may retry handle cleanup")
        try:
            closed = self._api.close(self._handle)
        except Exception as exc:
            raise WindowsGuardianFenceError("CloseHandle retry raised; handle remains quarantined") from exc
        if closed is not True:
            raise WindowsGuardianFenceError("CloseHandle retry failed; handle remains quarantined")
        object.__setattr__(self, "_closed", True)
        with self._registry_lock:
            if self._registry.get(self._name.casefold()) is self:
                self._registry.pop(self._name.casefold(), None)


# Backward-compatible public name; the coordinator consumes this exact enum.
ProcessObservation = ObserverDisposition


@dataclass(frozen=True)
class ProcessIdentityResult:
    status: ObserverDisposition
    observed_creation_filetime: int | None = None
    cleanup_pending: bool = False


class ProcessApi(Protocol):
    def open_process(self, pid: int) -> int | None: ...
    def wait(self, handle: int) -> int: ...
    def creation_filetime(self, handle: int) -> int: ...
    def last_error(self) -> int: ...
    def close(self, handle: int) -> bool: ...


_INSTANCE_RE = re.compile(r"^[0-9a-f]{32}$")


class WindowsProcessInstanceObserver:
    """Observes PID liveness and creation FILETIME; it never trusts caller exit flags.

    Instance IDs are validated as durable record labels. Windows proves PID plus
    creation time here; it does not independently attest application-level IDs.
    """

    def __init__(self, api: ProcessApi | None = None) -> None:
        if api is None:
            if os.name != "nt":
                raise WindowsGuardianFenceError("Win32 process observation is unavailable on this platform")
            api = _CtypesProcessApi()
        self._api = api
        self._pending_close_handles: list[int] = []
        self._pending_close_lock = threading.RLock()

    @property
    def pending_close_count(self) -> int:
        with self._pending_close_lock:
            return len(self._pending_close_handles)

    def retry_pending_closes(self) -> int:
        # Serialize retries with query-side enqueue; each pending handle has one closer.
        with self._pending_close_lock:
            remaining: list[int] = []
            for handle in self._pending_close_handles:
                try:
                    if self._api.close(handle) is not True:
                        remaining.append(handle)
                except Exception:
                    remaining.append(handle)
            self._pending_close_handles = remaining
            return len(remaining)

    def query(self, *, pid: int, process_creation_filetime: int,
              owner_instance_id: str, guardian_instance_id: str) -> ObserverDisposition:
        """Coordinator-compatible interface: return the exact disposition enum."""
        return self.query_detailed(pid=pid, process_creation_filetime=process_creation_filetime,
                                   owner_instance_id=owner_instance_id,
                                   guardian_instance_id=guardian_instance_id).status

    def query_detailed(self, *, pid: int, process_creation_filetime: int,
                       owner_instance_id: str, guardian_instance_id: str) -> ProcessIdentityResult:
        if (type(pid) is not int or not 1 <= pid <= 0xFFFFFFFF
                or type(process_creation_filetime) is not int
                or not 0 <= process_creation_filetime <= 0xFFFFFFFFFFFFFFFF
                or not isinstance(owner_instance_id, str) or not _INSTANCE_RE.fullmatch(owner_instance_id)
                or not isinstance(guardian_instance_id, str) or not _INSTANCE_RE.fullmatch(guardian_instance_id)):
            raise ValueError("persisted process identity is invalid")
        try:
            handle = self._api.open_process(pid)
        except Exception:
            return ProcessIdentityResult(ObserverDisposition.UNKNOWN)
        if handle is None or type(handle) is not int or handle <= 0:
            try:
                error = self._api.last_error()
            except Exception:
                return ProcessIdentityResult(ObserverDisposition.UNKNOWN)
            return ProcessIdentityResult(ObserverDisposition.NOT_FOUND if error == ERROR_INVALID_PARAMETER
                                         else ObserverDisposition.UNKNOWN)
        result = ProcessIdentityResult(ObserverDisposition.UNKNOWN)
        try:
            wait_result = self._api.wait(handle)
            if wait_result == WAIT_OBJECT_0:
                result = ProcessIdentityResult(ObserverDisposition.NOT_FOUND)
            elif wait_result == WAIT_TIMEOUT:
                observed = self._api.creation_filetime(handle)
                if type(observed) is not int or not 0 <= observed <= 0xFFFFFFFFFFFFFFFF:
                    result = ProcessIdentityResult(ObserverDisposition.UNKNOWN)
                else:
                    second_wait = self._api.wait(handle)
                    if second_wait == WAIT_OBJECT_0:
                        result = ProcessIdentityResult(ObserverDisposition.NOT_FOUND)
                    elif second_wait == WAIT_TIMEOUT:
                        result = ProcessIdentityResult(
                            ObserverDisposition.MATCH if observed == process_creation_filetime
                            else ObserverDisposition.PID_REUSED, observed)
        except Exception:
            result = ProcessIdentityResult(ObserverDisposition.UNKNOWN)
        try:
            closed = self._api.close(handle)
        except Exception:
            closed = False
        if closed is not True:
            with self._pending_close_lock:
                self._pending_close_handles.append(handle)
            return ProcessIdentityResult(ObserverDisposition.UNKNOWN,
                                         result.observed_creation_filetime, cleanup_pending=True)
        return result


class _CtypesMutexApi:
    requires_security_policy = True

    def __init__(self) -> None:
        from ctypes import wintypes
        self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._advapi = ctypes.WinDLL("advapi32", use_last_error=True)
        self._quarantined_handles: list[int] = []
        self._quarantine_lock = threading.RLock()

        class _SECURITY_ATTRIBUTES(ctypes.Structure):
            _fields_ = [
                ("nLength", wintypes.DWORD),
                ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL),
            ]
        class _ACL_SIZE_INFORMATION(ctypes.Structure):
            _fields_ = [("AceCount", wintypes.DWORD),
                        ("AclBytesInUse", wintypes.DWORD),
                        ("AclBytesFree", wintypes.DWORD)]
        class _ACE_HEADER(ctypes.Structure):
            _fields_ = [("AceType", ctypes.c_ubyte),
                        ("AceFlags", ctypes.c_ubyte),
                        ("AceSize", wintypes.WORD)]
        self._security_attributes_type = _SECURITY_ATTRIBUTES
        self._acl_size_information_type = _ACL_SIZE_INFORMATION
        self._ace_header_type = _ACE_HEADER

        self._convert_sddl = self._advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
        self._convert_sddl.restype = wintypes.BOOL
        self._convert_sddl.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                      ctypes.POINTER(ctypes.c_void_p),
                                      ctypes.POINTER(wintypes.ULONG)]
        self._get_security_info = self._advapi.GetSecurityInfo
        self._get_security_info.restype = wintypes.DWORD
        self._get_security_info.argtypes = [
            wintypes.HANDLE, ctypes.c_int, wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self._get_sd_control = self._advapi.GetSecurityDescriptorControl
        self._get_sd_control.restype = wintypes.BOOL
        self._get_sd_control.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.WORD),
                                        ctypes.POINTER(wintypes.DWORD)]
        self._get_acl_info = self._advapi.GetAclInformation
        self._get_acl_info.restype = wintypes.BOOL
        self._get_acl_info.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                      wintypes.DWORD, ctypes.c_int]
        self._get_ace = self._advapi.GetAce
        self._get_ace.restype = wintypes.BOOL
        self._get_ace.argtypes = [ctypes.c_void_p, wintypes.DWORD,
                                 ctypes.POINTER(ctypes.c_void_p)]
        self._sid_to_string = self._advapi.ConvertSidToStringSidW
        self._sid_to_string.restype = wintypes.BOOL
        self._sid_to_string.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
        self._get_length_sid = self._advapi.GetLengthSid
        self._get_length_sid.restype = wintypes.DWORD
        self._get_length_sid.argtypes = [ctypes.c_void_p]
        self._local_free = self._k.LocalFree
        self._local_free.restype = wintypes.HLOCAL
        self._local_free.argtypes = [wintypes.HLOCAL]
        self._w = wintypes
        self._create_ex = self._k.CreateMutexExW
        self._create_ex.restype = wintypes.HANDLE
        self._create_ex.argtypes = [ctypes.POINTER(_SECURITY_ATTRIBUTES),
                                   wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self._wait = self._k.WaitForSingleObject
        self._wait.restype = wintypes.DWORD
        self._wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._release = self._k.ReleaseMutex
        self._release.restype = wintypes.BOOL
        self._release.argtypes = [wintypes.HANDLE]
        self._close = self._k.CloseHandle
        self._close.restype = wintypes.BOOL
        self._close.argtypes = [wintypes.HANDLE]
        self._thread = self._k.GetCurrentThreadId
        self._thread.restype = wintypes.DWORD

    def create_mutex(self, name: str) -> int:
        """Unsecured low-level probe only; never used by native guard acquisition."""
        raise WindowsGuardianFenceError("unsecured CreateMutexW path is disabled")

    def _quarantine(self, handle: int) -> None:
        with self._quarantine_lock:
            if handle not in self._quarantined_handles:
                self._quarantined_handles.append(handle)

    def _close_or_quarantine(self, handle: int) -> bool:
        try:
            closed = self.close(handle) is True
        except Exception:
            closed = False
        if not closed:
            self._quarantine(handle)
        return closed

    def _read_and_validate_mutex_dacl(self, handle: int, policy: GuardianMutexSecurityPolicy) -> None:
        from .windows_service_identity import (
            validate_guardian_mutex_acl_entries, validate_guardian_mutex_owner_sid,
        )
        descriptor = ctypes.c_void_p()
        owner = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        try:
            error = int(self._get_security_info(
                handle, SE_KERNEL_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
                ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(descriptor),
            ))
            if error != 0:
                raise WindowsGuardianFenceError(f"GetSecurityInfo failed (Win32 error {error})")
            if not descriptor.value or not dacl.value:
                raise WindowsGuardianFenceError("mutex security descriptor has a NULL or absent DACL")
            control = self._w.WORD()
            revision = self._w.DWORD()
            if not self._get_sd_control(descriptor, ctypes.byref(control), ctypes.byref(revision)):
                raise WindowsGuardianFenceError("GetSecurityDescriptorControl failed")
            if ((control.value & (SE_DACL_PRESENT | SE_DACL_PROTECTED)) != (SE_DACL_PRESENT | SE_DACL_PROTECTED)
                    or (control.value & SE_DACL_DEFAULTED)):
                raise WindowsGuardianFenceError("mutex DACL is absent, defaulted, or not protected from inheritance")
            info = self._acl_size_information_type()
            if not self._get_acl_info(dacl, ctypes.byref(info), ctypes.sizeof(info), ACL_SIZE_INFORMATION_CLASS):
                raise WindowsGuardianFenceError("GetAclInformation failed")
            entries: list[tuple[str, int, str, int]] = []
            for index in range(int(info.AceCount)):
                ace = ctypes.c_void_p()
                if not self._get_ace(dacl, index, ctypes.byref(ace)) or not ace.value:
                    raise WindowsGuardianFenceError("GetAce failed")
                header = ctypes.cast(ace, ctypes.POINTER(self._ace_header_type)).contents
                if header.AceSize < 8:
                    raise WindowsGuardianFenceError("mutex DACL contains a truncated ACE")
                if header.AceType != ACCESS_ALLOWED_ACE_TYPE:
                    entries.append(("<unsupported-ace-type>", -1, "DENY_OR_UNSUPPORTED", int(header.AceFlags)))
                    continue
                mask = int(ctypes.c_uint32.from_address(ace.value + 4).value)
                sid_pointer = ctypes.c_void_p(ace.value + 8)
                sid_length = int(self._get_length_sid(sid_pointer))
                if sid_length <= 0 or 8 + sid_length != int(header.AceSize):
                    raise WindowsGuardianFenceError("mutex DACL ACE SID length does not match ACE bounds")
                sid_text = self._w.LPWSTR()
                if not self._sid_to_string(sid_pointer, ctypes.byref(sid_text)):
                    raise WindowsGuardianFenceError("ConvertSidToStringSidW failed for mutex ACE")
                try:
                    entries.append((sid_text.value, mask, "ALLOW", int(header.AceFlags)))
                finally:
                    if self._local_free(sid_text):
                        raise WindowsGuardianFenceError("LocalFree failed for mutex ACE SID string")
            try:
                validate_guardian_mutex_acl_entries(entries, policy.service_sid)
            except Exception as exc:
                raise WindowsGuardianFenceError("existing or newly created mutex DACL does not match the pinned policy") from exc
            if not owner.value:
                raise WindowsGuardianFenceError("mutex security descriptor has no owner SID")
            owner_text = self._w.LPWSTR()
            if not self._sid_to_string(owner, ctypes.byref(owner_text)):
                raise WindowsGuardianFenceError("ConvertSidToStringSidW failed for mutex owner")
            try:
                try:
                    validate_guardian_mutex_owner_sid(owner_text.value, policy.service_sid)
                except Exception as exc:
                    raise WindowsGuardianFenceError("mutex owner could rewrite the DACL and is not trusted") from exc
            finally:
                if self._local_free(owner_text):
                    raise WindowsGuardianFenceError("LocalFree failed for mutex owner SID string")
        finally:
            if descriptor.value and self._local_free(descriptor):
                raise WindowsGuardianFenceError("LocalFree failed for mutex security descriptor")

    def _assert_current_process_service_identity(self, policy: GuardianMutexSecurityPolicy) -> None:
        """Require the actual pinned virtual-service SID in this process token."""
        from .windows_service_identity import GuardianServiceIdentity
        identity = GuardianServiceIdentity()
        resolved_sid = identity.resolve_sid()
        if resolved_sid.casefold() != policy.service_sid.casefold():
            raise WindowsGuardianFenceError("mutex policy SID does not match the resolved XGPlatformGuardian service SID")
        identity.assert_process_is_service(os.getpid(), resolved_sid)

    def create_mutex_secure(self, name: str, policy: GuardianMutexSecurityPolicy) -> int:
        """Create/open with CreateMutexExW, then verify the actual kernel DACL.

        The requested handle rights include READ_CONTROL so GetSecurityInfo can
        inspect the object. Existing named objects are never trusted from their
        creation parameters: their live DACL is read and must match exactly.
        Any failed verification closes the handle; a failed close quarantines it.
        """
        validate_guardian_mutex_security_policy(policy)
        self._assert_current_process_service_identity(policy)
        descriptor = ctypes.c_void_p()
        if not self._convert_sddl(policy.sddl, 1, ctypes.byref(descriptor), None):
            raise WindowsGuardianFenceError("ConvertStringSecurityDescriptorToSecurityDescriptorW failed")
        handle = 0
        descriptor_free_failed = False
        try:
            attributes = self._security_attributes_type(
                ctypes.sizeof(self._security_attributes_type), descriptor, False
            )
            ctypes.set_last_error(0)
            value = self._create_ex(ctypes.byref(attributes), name, 0, policy.desired_access)
            error = ctypes.get_last_error()
            handle = int(value) if value else 0
        finally:
            if descriptor.value:
                descriptor_free_failed = bool(self._local_free(descriptor))
        if not handle:
            raise WindowsGuardianFenceError(f"CreateMutexExW with pinned Service SID DACL failed (Win32 error {error})")
        if error not in (0, ERROR_ALREADY_EXISTS):
            self._close_or_quarantine(handle)
            raise WindowsGuardianFenceError(f"CreateMutexExW returned an unexpected last-error value ({error})")
        if descriptor_free_failed:
            self._close_or_quarantine(handle)
            raise WindowsGuardianFenceError("security descriptor memory could not be released after mutex creation")
        try:
            self._read_and_validate_mutex_dacl(handle, policy)
        except Exception:
            self._close_or_quarantine(handle)
            raise
        # ERROR_ALREADY_EXISTS is informational only after the actual DACL has
        # been independently read and proven identical to the pinned policy.
        return handle

    def wait(self, handle: int, timeout_ms: int) -> int:
        return int(self._wait(handle, timeout_ms))

    def release(self, handle: int) -> bool:
        return bool(self._release(handle))

    def close(self, handle: int) -> bool:
        return bool(self._close(handle))

    def current_thread_id(self) -> int:
        return int(self._thread())


class _CtypesProcessApi:
    def __init__(self) -> None:
        from ctypes import wintypes
        self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._w = wintypes
        self._open = self._k.OpenProcess
        self._open.restype = wintypes.HANDLE
        self._open.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._wait = self._k.WaitForSingleObject
        self._wait.restype = wintypes.DWORD
        self._wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self._times = self._k.GetProcessTimes
        self._times.restype = wintypes.BOOL
        self._times.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
                                ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
                                ctypes.POINTER(wintypes.FILETIME)]
        self._close = self._k.CloseHandle
        self._close.restype = wintypes.BOOL
        self._close.argtypes = [wintypes.HANDLE]

    def open_process(self, pid: int) -> int | None:
        handle = self._open(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        return int(handle) if handle else None

    def wait(self, handle: int) -> int:
        return int(self._wait(handle, 0))

    def creation_filetime(self, handle: int) -> int:
        c = ctypes
        creation, exit_time, kernel, user = (self._w.FILETIME() for _ in range(4))
        if not self._times(handle, c.byref(creation), c.byref(exit_time), c.byref(kernel), c.byref(user)):
            raise WindowsGuardianFenceError("GetProcessTimes failed")
        return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)

    def last_error(self) -> int:
        return int(ctypes.get_last_error())

    def close(self, handle: int) -> bool:
        return bool(self._close(handle))
