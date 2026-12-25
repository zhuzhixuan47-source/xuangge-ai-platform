"""Windows Job Object-backed isolated execution for trusted read-only handlers.

This is process-tree/resource control, not an OS sandbox. No production handlers
are registered here; callers must supply a trusted, immutable handler allowlist.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from .legacy_test_worker_registry import LEGACY_TEST_HANDLER_REGISTRY
from .worker_termination import JobTerminationController
from .windows_suspended_process import (
    ResourceAcquisition, SuspendedProcessAcquisitionError,
    WindowsSuspendedProcessLauncher, create_suspended_worker_process,
)


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> None:
    raise ValueError("non-standard JSON constant")


def _strict_json_loads(raw: str) -> Any:
    return json.loads(
        raw, object_pairs_hook=_unique_json_object,
        parse_constant=_reject_json_constant,
    )


class WorkerError(RuntimeError):
    pass


class WorkerUnavailableError(WorkerError):
    pass


class WorkerTimeoutError(WorkerError):
    pass


class WorkerProtocolError(WorkerError):
    pass


@dataclass
class _UnresolvedWorker:
    process: Any
    job: Any
    reader: Any
    slots: Any
    native_handle_closed: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)


_UNRESOLVED_WORKERS_LOCK = threading.Lock()
_UNRESOLVED_WORKERS: list[_UnresolvedWorker] = []


def _retry_worker_cleanup(item: _UnresolvedWorker) -> bool:
    """Retry cleanup without releasing capacity until every owned resource is confirmed."""
    with item.lock:
        job_closed = item.job is None or getattr(item.job, "handle", None) is None
        if item.job is not None and not job_closed:
            try:
                item.job.close()
            except BaseException:
                pass
            job_closed = getattr(item.job, "handle", None) is None

        process_reaped = item.process is None
        if item.process is not None:
            try:
                if item.process.poll() is None:
                    try:
                        item.process.kill()
                    except BaseException:
                        pass
                    try:
                        item.process.wait(timeout=2)
                    except BaseException:
                        pass
                process_reaped = item.process.poll() is not None
            except BaseException:
                process_reaped = False

        streams_closed = item.process is None
        if item.process is not None:
            streams_closed = True
            for stream in (getattr(item.process, "stdin", None), getattr(item.process, "stdout", None)):
                if stream is None or getattr(stream, "closed", False):
                    continue
                try:
                    stream.close()
                except BaseException:
                    streams_closed = False
                if not getattr(stream, "closed", False):
                    streams_closed = False

        reader_stopped = item.reader is None
        if item.reader is not None:
            try:
                item.reader.join(timeout=1)
                reader_stopped = not item.reader.is_alive()
            except BaseException:
                reader_stopped = False

        thread_handle_closed = item.process is None or not hasattr(item.process, "close_thread_handle")
        if process_reaped and hasattr(item.process, "close_thread_handle"):
            try:
                item.process.close_thread_handle()
                thread_handle_closed = getattr(item.process._native, "thread_handle", None) == 0
            except BaseException:
                thread_handle_closed = False

        if (job_closed and process_reaped and streams_closed and reader_stopped
                and thread_handle_closed and not item.native_handle_closed):
            native_handle = getattr(item.process, "_handle", None) if item.process is not None else None
            if native_handle is None:
                item.native_handle_closed = True
            else:
                try:
                    native_handle.Close()
                    item.native_handle_closed = True
                except BaseException:
                    item.native_handle_closed = False

        complete = (job_closed and process_reaped and streams_closed and reader_stopped
                    and thread_handle_closed and item.native_handle_closed)
        if complete:
            item.slots.release()
        return complete


def unresolved_worker_count() -> int:
    with _UNRESOLVED_WORKERS_LOCK:
        return len(_UNRESOLVED_WORKERS)


def retry_unresolved_worker_cleanup() -> tuple[int, int]:
    """Retry quarantined cleanup records; return (recovered, remaining).

    This is an explicit maintenance operation. It never starts or retries a Handler.
    """
    with _UNRESOLVED_WORKERS_LOCK:
        pending = tuple(_UNRESOLVED_WORKERS)
    recovered_items = [item for item in pending if _retry_worker_cleanup(item)]
    if recovered_items:
        recovered_ids = {id(item) for item in recovered_items}
        with _UNRESOLVED_WORKERS_LOCK:
            _UNRESOLVED_WORKERS[:] = [
                item for item in _UNRESOLVED_WORKERS if id(item) not in recovered_ids
            ]
    return len(recovered_items), unresolved_worker_count()


@dataclass(frozen=True)
class HandlerRef:
    module: str
    function: str

    def __post_init__(self) -> None:
        dotted = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*$")
        if not dotted.fullmatch(self.module) or not dotted.fullmatch(self.function):
            raise ValueError("handler reference must use importable identifiers")
        if "." in self.function:
            raise ValueError("handler must be a top-level function")


@dataclass(frozen=True)
class WorkerResult:
    output: str
    duration_seconds: float
    status: str = "success"


class _WindowsJob:
    """Minimal Job Object wrapper; closing the handle kills all assigned processes."""

    JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JobObjectExtendedLimitInformation = 9

    def __init__(self, memory_limit_bytes: int) -> None:
        if os.name != "nt":
            raise WorkerUnavailableError("isolated workers require Windows Job Objects")
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_ulonglong),
                ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong),
                ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong),
                ("OtherTransferCount", ctypes.c_ulonglong),
            ]

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BASIC_LIMIT),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        class BASIC_ACCOUNTING(ctypes.Structure):
            _fields_ = [
                ("TotalUserTime", ctypes.c_longlong),
                ("TotalKernelTime", ctypes.c_longlong),
                ("ThisPeriodTotalUserTime", ctypes.c_longlong),
                ("ThisPeriodTotalKernelTime", ctypes.c_longlong),
                ("TotalPageFaultCount", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD),
                ("TotalTerminatedProcesses", wintypes.DWORD),
            ]

        self._ctypes = ctypes
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        self._kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self._kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD
        ]
        self._kernel32.SetInformationJobObject.restype = wintypes.BOOL
        self._kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self._kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL
        self._kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self._kernel32.TerminateJobObject.restype = wintypes.BOOL
        self._kernel32.QueryInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._kernel32.QueryInformationJobObject.restype = wintypes.BOOL
        self._accounting_type = BASIC_ACCOUNTING

        handle = self._kernel32.CreateJobObjectW(None, None)
        if not handle:
            raise WorkerUnavailableError("Job Object creation failed")
        self.handle = handle
        # Establish ownership at the first Python instruction after native creation.
        self._resource_acquisition = ResourceAcquisition(self, "job_factory")
        info = EXTENDED_LIMIT()
        info.BasicLimitInformation.LimitFlags = (
            self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE |
            self.JOB_OBJECT_LIMIT_PROCESS_MEMORY
        )
        info.ProcessMemoryLimit = memory_limit_bytes
        ok = self._kernel32.SetInformationJobObject(
            handle, self.JobObjectExtendedLimitInformation,
            ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok:
            try:
                self.close()
            except Exception as cleanup_error:
                if getattr(self, "handle", None) is not None:
                    raise SuspendedProcessAcquisitionError(
                        "Job Object configuration failed and native cleanup is unresolved",
                        self._resource_acquisition,
                    ) from cleanup_error
            if getattr(self, "handle", None) is None and not self._resource_acquisition.released:
                self._resource_acquisition.release("job_factory")
            raise WorkerUnavailableError("Job Object configuration failed")

    def assign_handle(self, process_handle: int) -> None:
        if type(process_handle) is not int or process_handle <= 0:
            raise WorkerUnavailableError("invalid process handle for Job assignment")
        if not self._kernel32.AssignProcessToJobObject(self.handle, process_handle):
            raise WorkerUnavailableError("Worker could not be assigned to Job Object")

    def assign(self, process: subprocess.Popen[bytes]) -> None:
        self.assign_handle(int(process._handle))

    def terminate(self, exit_code: int = 1) -> bool:
        handle = getattr(self, "handle", None)
        if not handle:
            return False
        return bool(self._kernel32.TerminateJobObject(handle, exit_code))

    def active_processes(self) -> int:
        handle = getattr(self, "handle", None)
        if not handle:
            raise WorkerUnavailableError("Job Object handle is not available")
        info = self._accounting_type()
        returned = self._ctypes.c_uint32(0)
        ok = self._kernel32.QueryInformationJobObject(
            handle, 1, self._ctypes.byref(info), self._ctypes.sizeof(info),
            self._ctypes.byref(returned),
        )
        if not ok:
            raise WorkerUnavailableError("Job active-process query failed")
        return int(info.ActiveProcesses)

    def close_handle_confirmed(self) -> bool:
        handle = getattr(self, "handle", None)
        if not handle:
            return True
        if not self._kernel32.CloseHandle(handle):
            return False
        self.handle = None
        return True

    def close(self) -> None:
        handle = getattr(self, "handle", None)
        if not handle:
            return
        if self._kernel32.CloseHandle(handle):
            self.handle = None
            return

        # A failed close does not trigger KILL_ON_JOB_CLOSE. Escalate termination
        # and verify the Job has zero active processes before releasing its handle.
        controller = JobTerminationController(timeout_seconds=0.5, retry_interval_seconds=0.025)

        def terminate(job_handle: int) -> bool:
            return bool(self._kernel32.TerminateJobObject(job_handle, 1))

        def active_processes(job_handle: int) -> int:
            info = self._accounting_type()
            returned = self._ctypes.c_uint32(0)
            ok = self._kernel32.QueryInformationJobObject(
                job_handle, 1, self._ctypes.byref(info), self._ctypes.sizeof(info),
                self._ctypes.byref(returned),
            )
            if not ok:
                raise WorkerUnavailableError("Job active-process query failed")
            return int(info.ActiveProcesses)

        report = controller.terminate_and_confirm(
            int(handle), terminate=terminate, active_processes=active_processes,
        )
        if not report.confirmed:
            raise WorkerUnavailableError(
                "Job termination could not be confirmed: " + report.reason
            )
        if not self._kernel32.CloseHandle(handle):
            raise WorkerUnavailableError("terminated Job Object handle could not be closed")
        self.handle = None
        raise WorkerUnavailableError("Job Object close failed; termination fallback was required")


class IsolatedWorkerExecutor:
    """Executes only constructor-allowlisted importable functions in child processes."""

    def __init__(
        self,
        handlers: Mapping[str, HandlerRef],
        *,
        import_root: str | Path,
        max_workers: int = 2,
        memory_limit_bytes: int = 128 * 1024 * 1024,
        max_request_bytes: int = 64 * 1024,
        cleanup_grace_seconds: float = 0.5,
    ) -> None:
        if not handlers or any(not isinstance(k, str) or not k for k in handlers):
            raise ValueError("a non-empty trusted handler allowlist is required")
        if any(not isinstance(v, HandlerRef) for v in handlers.values()):
            raise ValueError("handler allowlist values must be HandlerRef objects")
        for handler_id, ref in handlers.items():
            if LEGACY_TEST_HANDLER_REGISTRY.get(handler_id) != (ref.module, ref.function):
                raise ValueError("handler ID does not match the closed static registry")
        if not 1 <= max_workers <= 2:
            raise ValueError("max_workers must be 1 or 2")
        if not 16 * 1024 * 1024 <= memory_limit_bytes <= 512 * 1024 * 1024:
            raise ValueError("memory limit is outside the supported range")
        if not 1024 <= max_request_bytes <= 64 * 1024:
            raise ValueError("request limit must be 1 KiB to 64 KiB")
        if not 0.05 <= cleanup_grace_seconds <= 2:
            raise ValueError("cleanup grace must be 0.05 to 2 seconds")
        self._handlers = MappingProxyType(dict(handlers))
        self._import_root = Path(import_root).resolve(strict=True)
        self._entry = Path(__file__).with_name("_isolated_worker_entry.py")
        self._memory_limit = memory_limit_bytes
        self._max_request = max_request_bytes
        self._grace = cleanup_grace_seconds
        self._slots = threading.BoundedSemaphore(max_workers)

    @staticmethod
    def _minimal_environment() -> dict[str, str]:
        allowed = ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP")
        return {key: os.environ[key] for key in allowed if key in os.environ}

    def execute(
        self,
        handler_id: str,
        arguments: dict[str, Any],
        *,
        timeout_seconds: int,
        max_output_chars: int,
    ) -> WorkerResult:
        if handler_id not in self._handlers:
            raise WorkerUnavailableError("handler is not in the trusted allowlist")
        if not isinstance(arguments, dict):
            raise WorkerProtocolError("arguments must be a JSON object")
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 30:
            raise ValueError("timeout_seconds must be 1 to 30")
        if type(max_output_chars) is not int or not 1 <= max_output_chars <= 100_000:
            raise ValueError("max_output_chars must be 1 to 100000")
        try:
            payload = json.dumps(
                {"arguments": arguments}, ensure_ascii=False,
                separators=(",", ":"), allow_nan=False
            ).encode("utf-8") + b"\n"
        except (TypeError, ValueError, UnicodeError) as exc:
            raise WorkerProtocolError("arguments are not JSON serializable") from exc
        if len(payload) > self._max_request:
            raise WorkerProtocolError("worker request exceeds byte limit")
        if not self._slots.acquire(blocking=False):
            raise WorkerUnavailableError("worker concurrency limit reached")

        job = None
        process = None
        reader = None
        started = time.monotonic()
        try:
            if os.name != "nt":
                raise WorkerUnavailableError("Windows Job Objects are required")
            ref = self._handlers[handler_id]
            command = [
                sys.executable, "-I", "-S", str(self._entry),
                handler_id, str(max_output_chars),
            ]
            # Create the Worker suspended with an explicit three-handle allowlist.
            # The Job takes ownership before the primary thread is resumed.
            launcher = WindowsSuspendedProcessLauncher()
            process = create_suspended_worker_process(
                command, cwd=str(self._import_root), environment=self._minimal_environment(),
                launcher=launcher,
            )
            try:
                job = _WindowsJob(self._memory_limit)
                job.assign(process)
                launcher.resume(process._native)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=self._grace + 1)
                except Exception:
                    pass
                raise

            assert process.stdin is not None and process.stdout is not None
            process.stdin.write(payload)
            process.stdin.flush()
            process.stdin.close()

            output_chunks: list[bytes] = []
            output_size = 0
            overflow = threading.Event()
            output_limit = max_output_chars * 6 + 4096

            def drain_stdout() -> None:
                nonlocal output_size
                while True:
                    chunk = process.stdout.read(4096)
                    if not chunk:
                        return
                    output_size += len(chunk)
                    if output_size > output_limit:
                        overflow.set()
                        if job is not None:
                            job.close()
                        return
                    output_chunks.append(chunk)

            reader = threading.Thread(target=drain_stdout, daemon=True)
            reader.start()
            remaining = timeout_seconds - (time.monotonic() - started)
            try:
                exit_code = process.wait(timeout=max(0.001, remaining))
            except subprocess.TimeoutExpired as exc:
                if job is not None:
                    job.close()
                    job = None
                try:
                    process.wait(timeout=self._grace)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
                raise WorkerTimeoutError("worker exceeded its hard timeout; outcome is unknown") from exc
            reader.join(timeout=1)
            if overflow.is_set():
                raise WorkerProtocolError("worker response exceeded byte limit")
            if reader.is_alive():
                raise WorkerProtocolError("worker response pipe did not close")
            if exit_code != 0:
                raise WorkerError("worker exited abnormally; outcome is unknown")
            raw = b"".join(output_chunks)
            if len(raw) > output_limit:
                raise WorkerProtocolError("worker response exceeded byte limit")
            try:
                response = _strict_json_loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError) as exc:
                raise WorkerProtocolError("worker returned malformed JSON") from exc
            if not isinstance(response, dict) or not isinstance(response.get("status"), str):
                raise WorkerProtocolError("worker response schema is invalid")
            if response["status"] == "success":
                if (set(response) != {"status", "output"}
                        or not isinstance(response["output"], str)
                        or len(response["output"]) > max_output_chars):
                    raise WorkerProtocolError("worker success response schema is invalid")
                return WorkerResult(response["output"], time.monotonic() - started, "success")
            if response["status"] == "failed":
                if (set(response) != {"status", "error_type", "output"}
                        or not isinstance(response["error_type"], str)
                        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", response["error_type"])
                        or response["output"] != ""):
                    raise WorkerProtocolError("worker failure response schema is invalid")
                return WorkerResult("", time.monotonic() - started,
                                    "failed:" + response["error_type"])
            raise WorkerProtocolError("worker response status is invalid")
        except WorkerError:
            raise
        except Exception as exc:
            raise WorkerError("isolated worker failed closed") from exc
        finally:
            recovery = _UnresolvedWorker(process, job, reader, self._slots)
            if not _retry_worker_cleanup(recovery):
                # Keep the process/job/reader and the semaphore slot quarantined.
                # A later maintenance pass may reclaim them after OS cleanup recovers.
                with _UNRESOLVED_WORKERS_LOCK:
                    _UNRESOLVED_WORKERS.append(recovery)
                raise WorkerError("isolated worker cleanup is unresolved; capacity remains quarantined")
