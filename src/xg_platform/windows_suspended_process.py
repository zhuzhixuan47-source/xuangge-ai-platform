"""Narrow Windows CREATE_SUSPENDED process primitive with explicit handle inheritance.

No service installation, command shell, network, or Job creation is performed here.
The caller must assign the returned process to its Job before calling resume().
"""
from __future__ import annotations

import ctypes
import os
import subprocess
from dataclasses import dataclass
from typing import Mapping, Protocol, Sequence


CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
STARTF_USESTDHANDLES = 0x00000100
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
DUPLICATE_SAME_ACCESS = 0x00000002


class SuspendedProcessError(RuntimeError):
    pass


class ResourceAcquisition:
    """A single-owner token; ownership state is read-only to callers."""
    def __init__(self, resource, owner):
        if not isinstance(owner, str) or not owner:
            raise ValueError("resource owner must be non-empty")
        self._resource = resource
        self._owner = owner
        self._released = False
        import threading
        self._lock = threading.Lock()

    @property
    def resource(self):
        """The acquired object reference; callers cannot replace the resource."""
        return self._resource

    @property
    def owner(self):
        with self._lock:
            return self._owner

    @property
    def released(self):
        with self._lock:
            return self._released

    def transfer(self, expected, new):
        if not isinstance(new, str) or not new:
            raise ValueError("new resource owner must be non-empty")
        with self._lock:
            if self._released or self._owner != expected:
                raise SuspendedProcessError("resource ownership transfer rejected")
            self._owner = new

    def release(self, expected):
        with self._lock:
            if self._released or self._owner != expected:
                raise SuspendedProcessError("resource release rejected")
            self._released = True


class SuspendedProcessAcquisitionError(SuspendedProcessError):
    def __init__(self, message, acquisition):
        super().__init__(message)
        self.acquisition = acquisition


@dataclass
class NativeSuspendedProcess:
    process_id: int
    process_handle: int
    thread_handle: int
    process_handle_close_outcome_unknown: bool = False
    thread_handle_close_outcome_unknown: bool = False
    resume_committed: bool = False
    resume_outcome_unknown: bool = False


class SuspendedProcessApi(Protocol):
    def create_suspended(self, application: str, command_line: str, cwd: str,
                         environment: Mapping[str, str], std_handles: tuple[int, int, int]) -> NativeSuspendedProcess: ...
    def resume_thread(self, thread_handle: int) -> int: ...
    def terminate_process(self, process_handle: int, exit_code: int) -> bool: ...
    def wait_process(self, process_handle: int, timeout_ms: int) -> bool: ...
    def close_handle(self, handle: int) -> bool: ...
    def get_exit_code(self, process_handle: int) -> int: ...


class WindowsSuspendedProcessLauncher:
    """Creates a child suspended, inheriting exactly stdin/stdout/stderr handles."""

    def __init__(self, api: SuspendedProcessApi | None = None) -> None:
        if os.name != "nt" and api is None:
            raise SuspendedProcessError("Windows process creation is unavailable")
        self._api = api if api is not None else _CtypesSuspendedProcessApi()

    def create(self, command: Sequence[str], *, cwd: str, environment: Mapping[str, str],
               stdin_handle: int, stdout_handle: int, stderr_handle: int) -> NativeSuspendedProcess:
        if (not isinstance(command, (list, tuple)) or not command
                or any(not isinstance(part, str) or not part or "\x00" in part for part in command)):
            raise ValueError("command must be a non-empty argument sequence")
        if not isinstance(cwd, str) or not cwd or "\x00" in cwd:
            raise ValueError("cwd must be a non-empty path")
        if not isinstance(environment, Mapping) or any(
            not isinstance(k, str) or not k or "=" in k or "\x00" in k
            or not isinstance(v, str) or "\x00" in v for k, v in environment.items()
        ):
            raise ValueError("environment must contain valid string keys and values")
        handles = (stdin_handle, stdout_handle, stderr_handle)
        if any(type(handle) is not int or handle <= 0 for handle in handles) or len(set(handles)) != 3:
            raise ValueError("three distinct valid standard handles are required")
        application = command[0]
        if not os.path.isabs(application):
            raise ValueError("application path must be absolute")
        command_line = subprocess.list2cmdline(list(command))
        result = self._api.create_suspended(application, command_line, cwd, dict(environment), handles)
        acquisition = ResourceAcquisition(result, "launcher")
        if (not isinstance(result, NativeSuspendedProcess) or type(result.process_id) is not int
                or result.process_id <= 0 or type(result.process_handle) is not int
                or result.process_handle <= 0 or type(result.thread_handle) is not int
                or result.thread_handle <= 0 or result.process_handle == result.thread_handle):
            raise SuspendedProcessAcquisitionError(
                "CreateProcessW returned invalid process/thread handles", acquisition
            )
        try:
            acquisition.transfer("launcher", "worker_factory")
        except BaseException as transfer_error:
            handoff = SuspendedProcessAcquisitionError(
                "CreateProcessW result could not transfer to Worker factory owner", acquisition
            )
            handoff.transfer_error = transfer_error
            raise handoff from transfer_error
        result._resource_acquisition = acquisition
        return result

    def resume(self, process: NativeSuspendedProcess) -> None:
        if process.thread_handle_close_outcome_unknown:
            raise SuspendedProcessError("primary thread handle close outcome is unknown; retry prohibited")
        if process.resume_outcome_unknown:
            raise SuspendedProcessError("primary thread resume outcome is unknown; retry prohibited")
        if process.resume_committed and not process.thread_handle:
            raise SuspendedProcessError("primary thread has already been resumed and its handle retired")
        if not process.resume_committed:
            try:
                previous = self._api.resume_thread(process.thread_handle)
            except BaseException:
                # ResumeThread may have decremented the suspend count before
                # control was interrupted. Never issue a second resume blindly.
                process.resume_outcome_unknown = True
                raise
            if type(previous) is not int or previous != 1:
                # Even an unexpected positive count means ResumeThread changed
                # the suspend count. A retry could resume a thread unexpectedly.
                process.resume_outcome_unknown = True
                raise SuspendedProcessError("primary thread was not in the expected suspended state")
            # ResumeThread is the irreversible commit point. Once confirmed,
            # retries may close the HANDLE but must never resume the thread again.
            process.resume_committed = True
        if process.thread_handle:
            try:
                closed = self._api.close_handle(process.thread_handle)
            except BaseException:
                process.thread_handle_close_outcome_unknown = True
                raise
            if closed is not True:
                raise SuspendedProcessError("primary thread handle could not be closed after resume")
            process.thread_handle = 0

    def terminate_and_close(self, process: NativeSuspendedProcess, *, timeout_ms: int = 1000) -> bool:
        if process.thread_handle_close_outcome_unknown or process.process_handle_close_outcome_unknown:
            return False
        try:
            self._api.terminate_process(process.process_handle, 1)
        except Exception:
            pass
        try:
            if self._api.wait_process(process.process_handle, timeout_ms) is not True:
                return False
        except Exception:
            return False
        if process.thread_handle:
            try:
                closed = self._api.close_handle(process.thread_handle)
            except BaseException:
                process.thread_handle_close_outcome_unknown = True
                raise
            if closed is not True:
                return False
            process.thread_handle = 0
        if process.process_handle:
            try:
                closed = self._api.close_handle(process.process_handle)
            except BaseException:
                process.process_handle_close_outcome_unknown = True
                raise
            if closed is not True:
                return False
            process.process_handle = 0
        return True

    def cleanup_partial_result(self, acquisition: ResourceAcquisition, *, timeout_ms: int = 1000) -> bool:
        """Retry cleanup for a malformed native result with a unique process handle."""
        if not isinstance(acquisition, ResourceAcquisition) or acquisition.owner != "adapter":
            return False
        raw = acquisition.resource
        if acquisition.released:
            # release() commits _released before returning. If an interrupt is
            # raised immediately after that commit, a retry may acknowledge
            # completion only when both native handles are already retired.
            return (getattr(raw, "process_handle", None) == 0
                    and getattr(raw, "thread_handle", None) == 0
                    and not getattr(raw, "process_handle_close_outcome_unknown", False)
                    and not getattr(raw, "thread_handle_close_outcome_unknown", False))
        process_handle = getattr(raw, "process_handle", None)
        thread_handle = getattr(raw, "thread_handle", None)
        if (getattr(raw, "thread_handle_close_outcome_unknown", False)
                or getattr(raw, "process_handle_close_outcome_unknown", False)):
            return False
        if process_handle == 0 and thread_handle == 0:
            try:
                acquisition.release("adapter")
                return True
            except Exception:
                return False
        if type(process_handle) is not int or process_handle <= 0:
            return False
        if type(thread_handle) is int and thread_handle > 0 and thread_handle == process_handle:
            return False
        try:
            self._api.terminate_process(process_handle, 1)
            if self._api.wait_process(process_handle, timeout_ms) is not True:
                return False
            if type(thread_handle) is int and thread_handle > 0:
                try:
                    thread_closed = self._api.close_handle(thread_handle)
                except BaseException:
                    # The native side effect may have happened before Python
                    # observed the exception; preserve evidence and forbid retry.
                    raw.thread_handle_close_outcome_unknown = True
                    raise
                if thread_closed is not True:
                    return False
                raw.thread_handle = 0
            try:
                process_closed = self._api.close_handle(process_handle)
            except BaseException:
                raw.process_handle_close_outcome_unknown = True
                raise
            if process_closed is not True:
                return False
            raw.process_handle = 0
            acquisition.release("adapter")
            return True
        except Exception:
            return False


class _CtypesSuspendedProcessApi:
    def __init__(self) -> None:
        if os.name != "nt":
            raise SuspendedProcessError("Win32 API requires Windows")
        self.c = ctypes
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.k.GetCurrentProcess.restype = ctypes.c_void_p

    def create_suspended(self, application, command_line, cwd, environment, std_handles):
        c = self.c
        from ctypes import wintypes

        class STARTUPINFO(c.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR),
                        ("lpDesktop", wintypes.LPWSTR), ("lpTitle", wintypes.LPWSTR),
                        ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD),
                        ("dwXCountChars", wintypes.DWORD), ("dwYCountChars", wintypes.DWORD),
                        ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                        ("lpReserved2", c.POINTER(c.c_ubyte)), ("hStdInput", wintypes.HANDLE),
                        ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE)]

        class STARTUPINFOEX(c.Structure):
            _fields_ = [("StartupInfo", STARTUPINFO), ("lpAttributeList", c.c_void_p)]

        class PROCESS_INFORMATION(c.Structure):
            _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                        ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

        k = self.k
        def setup(name, restype, argtypes):
            fn = getattr(k, name); fn.restype = restype; fn.argtypes = argtypes; return fn
        get_size = setup("InitializeProcThreadAttributeList", wintypes.BOOL,
                         [c.c_void_p, wintypes.DWORD, wintypes.DWORD, c.POINTER(c.c_size_t)])
        update = setup("UpdateProcThreadAttribute", wintypes.BOOL,
                       [c.c_void_p, wintypes.DWORD, c.c_size_t, c.c_void_p, c.c_size_t, c.c_void_p, c.c_void_p])
        delete = setup("DeleteProcThreadAttributeList", None, [c.c_void_p])
        duplicate = setup("DuplicateHandle", wintypes.BOOL,
                          [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE, c.POINTER(wintypes.HANDLE),
                           wintypes.DWORD, wintypes.BOOL, wintypes.DWORD])
        close = setup("CloseHandle", wintypes.BOOL, [wintypes.HANDLE])
        create = setup("CreateProcessW", wintypes.BOOL,
                       [wintypes.LPCWSTR, wintypes.LPWSTR, c.c_void_p, c.c_void_p, wintypes.BOOL,
                        wintypes.DWORD, c.c_void_p, wintypes.LPCWSTR, c.POINTER(STARTUPINFOEX),
                        c.POINTER(PROCESS_INFORMATION)])
        current = k.GetCurrentProcess()
        duplicates = []
        attr_mem = None
        attr_initialized = False
        pi = PROCESS_INFORMATION()
        try:
            for source in std_handles:
                target = wintypes.HANDLE()
                if not duplicate(current, wintypes.HANDLE(source), current, c.byref(target), 0, True, DUPLICATE_SAME_ACCESS):
                    raise SuspendedProcessError("standard handle duplication failed")
                duplicates.append(target)
            handle_array = (wintypes.HANDLE * len(duplicates))(*duplicates)
            size = c.c_size_t(0)
            get_size(None, 1, 0, c.byref(size))
            if not size.value:
                raise SuspendedProcessError("attribute-list size query failed")
            attr_mem = c.create_string_buffer(size.value)
            if not get_size(attr_mem, 1, 0, c.byref(size)):
                raise SuspendedProcessError("attribute-list initialization failed")
            attr_initialized = True
            if not update(attr_mem, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST, c.byref(handle_array),
                          c.sizeof(handle_array), None, None):
                raise SuspendedProcessError("explicit handle-list setup failed")
            startup = STARTUPINFOEX()
            startup.StartupInfo.cb = c.sizeof(STARTUPINFOEX)
            startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput, startup.StartupInfo.hStdError = duplicates
            startup.lpAttributeList = c.cast(attr_mem, c.c_void_p)
            cmd = c.create_unicode_buffer(command_line)
            env_block = "\x00".join(f"{k}={v}" for k, v in sorted(environment.items(), key=lambda item:item[0].upper())) + "\x00"
            env_buf = c.create_unicode_buffer(env_block)
            flags = CREATE_SUSPENDED | CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT | CREATE_UNICODE_ENVIRONMENT
            if not create(application, cmd, None, None, True, flags, c.cast(env_buf, c.c_void_p),
                          cwd, c.byref(startup), c.byref(pi)):
                raise SuspendedProcessError(f"CreateProcessW failed: {c.get_last_error()}")
            return NativeSuspendedProcess(int(pi.dwProcessId), int(pi.hProcess), int(pi.hThread))
        finally:
            if attr_initialized:
                delete(attr_mem)
            for handle in duplicates:
                close(handle)

    def resume_thread(self, thread_handle):
        fn = self.k.ResumeThread; fn.restype = self.c.c_uint32; fn.argtypes = [self.c.c_void_p]
        return int(fn(thread_handle))

    def terminate_process(self, process_handle, exit_code):
        fn = self.k.TerminateProcess; fn.restype = self.c.c_int; fn.argtypes = [self.c.c_void_p, self.c.c_uint32]
        return bool(fn(process_handle, exit_code))

    def wait_process(self, process_handle, timeout_ms):
        fn = self.k.WaitForSingleObject; fn.restype = self.c.c_uint32; fn.argtypes = [self.c.c_void_p, self.c.c_uint32]
        return int(fn(process_handle, timeout_ms)) == 0

    def close_handle(self, handle):
        fn = self.k.CloseHandle; fn.restype = self.c.c_int; fn.argtypes = [self.c.c_void_p]
        return bool(fn(handle))

    def get_exit_code(self, process_handle):
        from ctypes import wintypes
        fn = self.k.GetExitCodeProcess; fn.restype = wintypes.BOOL
        fn.argtypes = [wintypes.HANDLE, self.c.POINTER(wintypes.DWORD)]
        code = wintypes.DWORD()
        if not fn(process_handle, self.c.byref(code)):
            raise SuspendedProcessError("GetExitCodeProcess failed")
        return int(code.value)


class _NativeHandle(int):
    """Integer-compatible process handle with the Close method expected by cleanup."""
    def __new__(cls, value: int, api):
        obj = int.__new__(cls, value)
        obj._api = api
        obj.closed = False
        obj.close_outcome_unknown = False
        return obj

    def Close(self):
        if self.closed:
            return
        if self.close_outcome_unknown:
            raise SuspendedProcessError("native process handle close outcome is unknown; retry prohibited")
        try:
            closed = self._api.close_handle(int(self))
        except BaseException:
            # CloseHandle may have succeeded before control returned to Python.
            self.close_outcome_unknown = True
            raise
        if closed is not True:
            raise SuspendedProcessError("native process handle CloseHandle failed")
        self.closed = True


class SuspendedWorkerProcess:
    """Popen-compatible narrow wrapper around a suspended native Worker and two pipes."""
    def __init__(self, launcher: WindowsSuspendedProcessLauncher, native: NativeSuspendedProcess,
                 stdin_stream, stdout_stream, command: Sequence[str]) -> None:
        self._launcher = launcher
        self._native = native
        self.stdin = stdin_stream
        self.stdout = stdout_stream
        self.stderr = None
        self.args = list(command)
        self.pid = native.process_id
        self._handle = _NativeHandle(native.process_handle, launcher._api)
        self._thread_handle_close_outcome_unknown = False
        self._returncode = None

    def poll(self):
        if self._returncode is not None:
            return self._returncode
        if self._launcher._api.wait_process(self._native.process_handle, 0) is not True:
            return None
        self._returncode = self._launcher._api.get_exit_code(self._native.process_handle)
        return self._returncode

    def wait(self, timeout=None):
        if self._returncode is not None:
            return self._returncode
        timeout_ms = 0xFFFFFFFF if timeout is None else max(0, int(float(timeout) * 1000))
        if self._launcher._api.wait_process(self._native.process_handle, timeout_ms) is not True:
            raise subprocess.TimeoutExpired(self.args, timeout)
        self._returncode = self._launcher._api.get_exit_code(self._native.process_handle)
        return self._returncode

    def kill(self):
        self._launcher._api.terminate_process(self._native.process_handle, 1)

    def close_thread_handle(self):
        if self._thread_handle_close_outcome_unknown:
            raise SuspendedProcessError("primary thread handle close outcome is unknown; retry prohibited")
        if self._native.thread_handle:
            try:
                closed = self._launcher._api.close_handle(self._native.thread_handle)
            except BaseException:
                # Preserve the numeric handle as evidence, but never submit it
                # to CloseHandle again after an uncommitted native outcome.
                self._thread_handle_close_outcome_unknown = True
                raise
            if closed is not True:
                raise SuspendedProcessError("primary thread handle close failed")
            self._native.thread_handle = 0


def create_suspended_worker_process(command: Sequence[str], *, cwd: str,
                                   environment: Mapping[str, str], launcher: WindowsSuspendedProcessLauncher | None = None) -> SuspendedWorkerProcess:
    """Create a Worker suspended with only its three standard handles inherited.

    Job creation/assignment and ResumeThread are intentionally left to the caller.
    """
    if os.name != "nt":
        raise SuspendedProcessError("suspended Worker creation requires Windows")
    import msvcrt
    stdin_read = stdin_write = stdout_read = stdout_write = devnull_fd = None
    stdin_stream = stdout_stream = None
    native = None
    launcher = launcher or WindowsSuspendedProcessLauncher()
    try:
        stdin_read, stdin_write = os.pipe()
        stdout_read, stdout_write = os.pipe()
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        child_handles = (msvcrt.get_osfhandle(stdin_read), msvcrt.get_osfhandle(stdout_write),
                         msvcrt.get_osfhandle(devnull_fd))
        native = launcher.create(command, cwd=cwd, environment=environment,
                                 stdin_handle=child_handles[0], stdout_handle=child_handles[1],
                                 stderr_handle=child_handles[2])
        os.close(stdin_read); stdin_read = None
        os.close(stdout_write); stdout_write = None
        os.close(devnull_fd); devnull_fd = None
        stdin_stream = os.fdopen(stdin_write, "wb", buffering=0); stdin_write = None
        stdout_stream = os.fdopen(stdout_read, "rb", buffering=0); stdout_read = None
        return SuspendedWorkerProcess(launcher, native, stdin_stream, stdout_stream, command)
    except BaseException as exc:
        acquisition = getattr(exc, "acquisition", None)
        handoff_error = None
        if isinstance(acquisition, ResourceAcquisition) and acquisition.owner == "launcher":
            try:
                acquisition.transfer("launcher", "worker_factory")
            except BaseException as transfer_error:
                handoff_error = SuspendedProcessAcquisitionError(
                    "Partial CreateProcessW result could not transfer to Worker factory owner",
                    acquisition,
                )
                handoff_error.transfer_error = transfer_error
        local_cleanup_errors = []
        for fd in (stdin_read, stdin_write, stdout_read, stdout_write, devnull_fd):
            if fd is not None:
                try:
                    os.close(fd)
                except BaseException as cleanup_exc:
                    # Continue to native ownership handoff even when a CRT
                    # descriptor close is interrupted or has unknown outcome.
                    local_cleanup_errors.append(cleanup_exc)
        for stream in (stdin_stream, stdout_stream):
            if stream is not None:
                try:
                    stream.close()
                except BaseException as cleanup_exc:
                    # A stream close may have performed its OS side effect
                    # before raising; never let it bypass native quarantine.
                    local_cleanup_errors.append(cleanup_exc)
        if local_cleanup_errors:
            try:
                exc._factory_local_cleanup_errors = tuple(local_cleanup_errors)
            except Exception:
                pass
        if native is not None:
            acquisition = getattr(native, "_resource_acquisition", None)
            if not isinstance(acquisition, ResourceAcquisition):
                # The native result exists even if a custom launcher omitted
                # its token; create an explicit owner reference before cleanup.
                acquisition = ResourceAcquisition(native, "worker_factory")
                native._resource_acquisition = acquisition
            elif acquisition.owner == "launcher" and handoff_error is None:
                try:
                    acquisition.transfer("launcher", "worker_factory")
                except BaseException as transfer_error:
                    handoff_error = SuspendedProcessAcquisitionError(
                        "Native Worker result could not transfer to Worker factory owner",
                        acquisition,
                    )
                    handoff_error.transfer_error = transfer_error
            if handoff_error is not None:
                raise handoff_error from handoff_error.transfer_error
            cleanup_error = None
            try:
                cleanup_confirmed = launcher.terminate_and_close(native) is True
            except BaseException as cleanup_exc:
                # Cleanup can itself be interrupted after a native side effect.
                # Do not let that exception bypass the acquisition handoff.
                cleanup_confirmed = False
                cleanup_error = cleanup_exc
            if acquisition.owner == "worker_factory" and not acquisition.released:
                if cleanup_confirmed:
                    acquisition.release("worker_factory")
                else:
                    raise SuspendedProcessAcquisitionError(
                        "Worker wrapper construction failed; native handles remain quarantined",
                        acquisition,
                    ) from (cleanup_error or exc)
        if handoff_error is not None:
            raise handoff_error from handoff_error.transfer_error
        raise
