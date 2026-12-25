"""Concrete, opt-in Win32 GatewayHostApi adapter.

Importing this module has no OS side effects. Process creation is disabled unless
`allow_process_creation=True` is explicitly supplied. This adapter does not
install/start a Windows service or register production handlers.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .gateway_service_host import GatewayHostError, SuspendedWorker, WorkerBootstrap
from .worker_handler_registry import STATIC_HANDLER_REGISTRY
from .windows_service_identity import ServiceIdentity
from .windows_suspended_process import ResourceAcquisition, SuspendedProcessAcquisitionError
from .windows_resource_acquisition import (PipeResourceBundle, ResourceAcquisition as PipeResourceAcquisition,
    ResourceAcquisitionError as PipeResourceAcquisitionError, PartialPipeAcquisitionError,
    OverlappedOperationBundle, ResourceQuarantineRegistry)


@dataclass
class _WorkerState:
    worker: SuspendedWorker
    process: Any
    handler_id: str
    arguments: dict[str, Any]
    resumed: bool = False
    request_sent: bool = False
    request_send_outcome_unknown: bool = False
    pipe_session: Any = None
    job_handle: int = 0
    reader_done: threading.Event = field(default_factory=threading.Event)
    reader_thread: threading.Thread | None = None
    output: bytearray = field(default_factory=bytearray)
    output_error: str | None = None
    close_lock: threading.Lock = field(default_factory=threading.Lock)
    stream_close_outcome_unknown: set[str] = field(default_factory=set)
    process_handle_close_outcome_unknown: bool = False


class Win32GatewayHostAdapter:
    """Maps GatewayHostApi calls to existing narrow Win32 primitives.

    All native dependencies can be injected for deterministic Fake API tests.
    The default constructor remains inert: no process may be created until the
    caller explicitly opts in, and service identity must still pass SID checks.
    """

    def __init__(
        self,
        *,
        project_root: str | Path,
        allow_process_creation: bool = False,
        memory_limit_bytes: int = 128 * 1024 * 1024,
        max_request_bytes: int = 64 * 1024,
        max_output_chars: int = 100_000,
        process_factory: Callable[..., Any] | None = None,
        process_launcher: Any = None,
        job_factory: Callable[[], Any] | None = None,
        pipe_api: Any = None,
        connection_factory: Callable[[int], Any] | None = None,
        connection_api: Any = None,
        identity_api: Any = None,
        transport: Any = None,
    ) -> None:
        self._root = Path(project_root).resolve(strict=True)
        self._entry = Path(__file__).with_name("_tool_worker_entry.py").resolve(strict=True)
        if not 16 * 1024 * 1024 <= memory_limit_bytes <= 512 * 1024 * 1024:
            raise ValueError("memory limit is outside the supported range")
        if not 1024 <= max_request_bytes <= 64 * 1024:
            raise ValueError("request limit must be 1 KiB to 64 KiB")
        if not 1 <= max_output_chars <= 100_000:
            raise ValueError("output limit must be 1 to 100000 characters")
        if type(allow_process_creation) is not bool:
            raise ValueError("allow_process_creation must be an explicit boolean")
        self._allow_process_creation = allow_process_creation
        self._memory_limit = memory_limit_bytes
        self._max_request = max_request_bytes
        self._max_output = max_output_chars
        self._process_factory = process_factory
        self._launcher = process_launcher
        self._job_factory = job_factory
        self._pipe_api = pipe_api
        self._connection_factory = connection_factory
        self._connection_api = connection_api
        self._identity_api = identity_api
        self._transport = transport
        self._workers: dict[int, _WorkerState] = {}
        self._jobs: dict[int, Any] = {}
        self._job_acquisitions: dict[int, ResourceAcquisition] = {}
        # Handles whose CloseHandle outcome was interrupted/unknown are never
        # retried: Windows may already have closed and reused the numeric value.
        self._job_close_unknown: set[int] = set()
        # Native close and acquisition-token retirement are separate commits.
        # Keep the native-close commit until the token and registry are retired.
        self._job_close_committed: set[int] = set()
        # Per-numeric-handle single-flight locks serialize native close through
        # token release and registry retirement. Keep lock objects for adapter
        # lifetime so a concurrent caller cannot race lock replacement.
        self._job_close_locks: dict[int, threading.Lock] = {}
        self._pipe_bundles: dict[int, PipeResourceBundle] = {}
        self._pipe_quarantine = ResourceQuarantineRegistry()
        # Resources returned by factories but not safely adoptable stay strongly
        # referenced here until every cleanup step is confirmed.
        self._unresolved: list[dict[str, Any]] = []
        self._unresolved_cleanup_lock = threading.Lock()
        self._unresolved_cleanup_inflight = 0
        self._lock = threading.RLock()

    @staticmethod
    def _minimal_environment() -> dict[str, str]:
        allowed = ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP")
        return {key: os.environ[key] for key in allowed if key in os.environ}

    @staticmethod
    def _handle_value(value: Any) -> int:
        if type(value) is int:
            return value
        raw = getattr(value, "value", None)
        if type(raw) is int:
            return raw
        raise GatewayHostError("Win32 API returned an invalid native handle")

    def _identity(self):
        if self._identity_api is None:
            from .windows_service_identity import _Win32IdentityApi
            self._identity_api = _Win32IdentityApi()
        return self._identity_api

    def _pipes(self):
        if self._pipe_api is None:
            from .windows_named_pipe import _Win32NamedPipeApi
            self._pipe_api = _Win32NamedPipeApi()
        return self._pipe_api

    def _connection(self, handle: int, pipe_bundle: PipeResourceBundle | None = None):
        if self._connection_factory is not None:
            return self._connection_factory(handle)
        from .windows_pipe_connection import Win32PipeConnection, _CtypesPipeConnectionApi
        if self._connection_api is None:
            self._connection_api = _CtypesPipeConnectionApi()
        return Win32PipeConnection(handle, self._connection_api, pipe_bundle=pipe_bundle,
                                   quarantine_registry=self._pipe_quarantine)

    def _pipe_transport(self):
        if self._transport is None:
            from .windows_pipe_transport import Win32OverlappedTransport
            self._transport = Win32OverlappedTransport(quarantine_registry=self._pipe_quarantine)
        return self._transport

    def _process_state(self, worker: SuspendedWorker) -> _WorkerState:
        with self._lock:
            state = self._workers.get(worker.pid)
        if state is None or state.worker != worker:
            raise GatewayHostError("Worker handle is not owned by this Host adapter")
        return state

    def current_process_id(self) -> int:
        return os.getpid()

    def resolve_service_sid(self) -> str:
        return ServiceIdentity().resolve_sid(self._identity())

    def process_has_sid(self, process_id: int, sid: str) -> bool:
        return self._identity().process_has_sid(process_id, sid)

    def create_worker_suspended(
        self, handler_id: str, arguments: dict[str, Any], bootstrap: WorkerBootstrap
    ) -> SuspendedWorker:
        if not self._allow_process_creation:
            raise GatewayHostError("Win32 Worker process creation is disabled in this adapter instance")
        if handler_id not in STATIC_HANDLER_REGISTRY or not isinstance(arguments, dict):
            raise GatewayHostError("Worker request is outside the static handler contract")
        if self._process_factory is None:
            from .windows_suspended_process import create_suspended_worker_process
            factory = create_suspended_worker_process
        else:
            factory = self._process_factory
        if self._launcher is None:
            from .windows_suspended_process import WindowsSuspendedProcessLauncher
            self._launcher = WindowsSuspendedProcessLauncher()
        command = [sys.executable, "-I", "-S", str(self._entry), handler_id, str(self._max_output)]
        environment = self._minimal_environment()
        environment.update(dict(bootstrap.environment))
        try:
            process = factory(
                command, cwd=str(self._root), environment=environment, launcher=self._launcher
            )
        except BaseException as exc:
            acquisition = getattr(exc, "acquisition", None)
            transfer_error = getattr(exc, "transfer_error", None)
            if isinstance(acquisition, ResourceAcquisition):
                if acquisition.owner == "worker_factory" and transfer_error is None:
                    try:
                        acquisition.transfer("worker_factory", "adapter")
                    except BaseException as handoff_exc:
                        transfer_error = handoff_exc
                unsafe_handoff = transfer_error is not None or acquisition.owner != "adapter"
                with self._lock:
                    self._unresolved.append({
                        "kind": "partial_process", "resource": acquisition,
                        "acquisition": acquisition,
                        "reason": "Worker factory failed during native ownership handoff",
                        "handle_alias": unsafe_handoff,
                    })
                if transfer_error is not None and not isinstance(transfer_error, Exception):
                    raise transfer_error
            if not isinstance(exc, Exception):
                raise
            raise GatewayHostError("Worker factory failed; any returned native resources were quarantined") from exc
        native = getattr(process, "_native", None)
        acquisition = getattr(native, "_resource_acquisition", None)
        if isinstance(acquisition, ResourceAcquisition) and acquisition.owner == "worker_factory":
            try:
                acquisition.transfer("worker_factory", "adapter")
            except BaseException as transfer_error:
                with self._lock:
                    self._unresolved.append({
                        "kind": "partial_process", "resource": process,
                        "acquisition": acquisition,
                        "reason": "Worker token ownership transfer failed after factory return",
                        "handle_alias": True,
                    })
                if not isinstance(transfer_error, Exception):
                    raise
                raise GatewayHostError(
                    "Worker token ownership transfer failed; native process quarantined"
                ) from transfer_error
        pid = getattr(process, "pid", None)
        process_handle = getattr(native, "process_handle", None)
        thread_handle = getattr(native, "thread_handle", None)
        valid = (native is not None and type(pid) is int and pid > 0
                 and type(process_handle) is int and process_handle > 0
                 and type(thread_handle) is int and thread_handle > 0
                 and process_handle != thread_handle)
        with self._lock:
            duplicate_pid = valid and pid in self._workers
            duplicate_handle = valid and any(
                process_handle in (v.worker.process_handle, v.worker.thread_handle)
                or thread_handle in (v.worker.process_handle, v.worker.thread_handle)
                for v in self._workers.values()
            )
        if not valid or duplicate_pid or duplicate_handle:
            # Do not lose a factory-created object when it cannot be adopted.
            # Never close a numeric handle that aliases an already-owned handle.
            alias = duplicate_handle
            cleanup_confirmed = False
            cleanup_interruption = None
            stream_close_unknown = set()
            if not alias:
                try:
                    if native is not None and type(process_handle) is int and process_handle > 0:
                        if type(thread_handle) is int and thread_handle > 0 and thread_handle != process_handle:
                            cleanup_confirmed = self._launcher.terminate_and_close(native)
                        else:
                            process.kill()
                            process.wait(timeout=1.0)
                    else:
                        process.kill()
                        process.wait(timeout=1.0)
                except BaseException as exc:
                    cleanup_confirmed = False
                    cleanup_interruption = exc
                for stream_name in ("stdin", "stdout"):
                    stream = getattr(process, stream_name, None)
                    if stream is not None:
                        try:
                            stream.close()
                        except BaseException as exc:
                            stream_close_unknown.add(stream_name)
                            cleanup_confirmed = False
                            if cleanup_interruption is None or (isinstance(cleanup_interruption, Exception) and not isinstance(exc, Exception)):
                                cleanup_interruption = exc
                acquisition = getattr(native, "_resource_acquisition", None)
                if cleanup_confirmed and acquisition is not None and acquisition.owner == "adapter":
                    try:
                        acquisition.release("adapter")
                    except BaseException as exc:
                        cleanup_confirmed = False
                        cleanup_interruption = exc
            if not cleanup_confirmed:
                with self._lock:
                    self._unresolved.append({
                        "kind": "process", "resource": process,
                        "reason": "malformed or colliding process factory result",
                        "handle_alias": alias or bool(stream_close_unknown),
                        "stream_close_unknown": sorted(stream_close_unknown),
                    })
            if cleanup_interruption is not None and not isinstance(cleanup_interruption, Exception):
                raise cleanup_interruption
            reason = ("duplicate Worker PID" if duplicate_pid else
                      "duplicate Worker native handle" if duplicate_handle else
                      "invalid native process/thread handles")
            raise GatewayHostError("suspended process factory returned " + reason)
        worker = SuspendedWorker(pid, process_handle, thread_handle)
        state = _WorkerState(worker, process, handler_id, dict(arguments))
        with self._lock:
            # Recheck under the ownership lock; no concurrent factory can claim PID/handles.
            if worker.pid in self._workers or any(
                process_handle in (v.worker.process_handle, v.worker.thread_handle)
                or thread_handle in (v.worker.process_handle, v.worker.thread_handle)
                for v in self._workers.values()
            ):
                self._unresolved.append({
                    "kind": "process", "resource": process,
                    "reason": "process ownership collision during adoption",
                    "handle_alias": True,
                })
                raise GatewayHostError("duplicate Worker PID or native handle returned by process factory")
            self._workers[worker.pid] = state
        return worker

    def verify_worker_suspended(self, worker: SuspendedWorker) -> bool:
        state = self._process_state(worker)
        native = state.process._native
        return not state.resumed and type(native.thread_handle) is int and native.thread_handle > 0

    def create_kill_on_close_job(self) -> int:
        try:
            if self._job_factory is None:
                from .isolated_worker import _WindowsJob
                job = _WindowsJob(self._memory_limit)
            else:
                job = self._job_factory()
        except BaseException as exc:
            # Factories that fail after OS allocation must expose their partial token.
            partial = getattr(exc, "acquisition", None)
            if isinstance(partial, ResourceAcquisition) and not partial.released:
                transfer_error = None
                try:
                    if partial.owner != "adapter":
                        partial.transfer(partial.owner, "adapter")
                except BaseException as transfer_exc:
                    transfer_error = transfer_exc
                with self._lock:
                    self._unresolved.append({
                        "kind": "job_acquisition" if transfer_error is None else "job_invalid_acquisition",
                        "resource": partial,
                        "acquisition": partial,
                        "reason": ("Job factory raised after acquiring a resource" if transfer_error is None
                                   else "Job acquisition ownership transfer failed; native ownership quarantined"),
                        "handle_alias": transfer_error is not None,
                    })
                if transfer_error is not None:
                    if not isinstance(transfer_error, Exception):
                        raise transfer_error
                    raise GatewayHostError(
                        "Job factory acquisition ownership transfer failed; resource quarantined"
                    ) from transfer_error
                raise GatewayHostError("Job factory failed after resource acquisition; resource quarantined") from exc
            raise

        # Adopt the factory's token when it established ownership at native
        # allocation; injected factories without a token are wrapped on return.
        acquisition = getattr(job, "_resource_acquisition", None)
        if isinstance(acquisition, ResourceAcquisition):
            invalid_reason = None
            transfer_error = None
            if acquisition.resource is not job:
                invalid_reason = "Job factory token references a different resource"
            elif acquisition.released:
                invalid_reason = "Job factory token was already released"
            else:
                transfer_error = None
                try:
                    if acquisition.owner != "adapter":
                        acquisition.transfer(acquisition.owner, "adapter")
                except BaseException as exc:
                    # Ownership transfer can be interrupted after the factory
                    # returned a native Job. Quarantine before propagating any
                    # interruption; never let the partial resource lose its owner.
                    transfer_error = exc
                    invalid_reason = "Job factory token ownership transfer failed"
            if invalid_reason is not None:
                # Keep strong references to BOTH the returned Job and its suspect
                # token. Their native-handle relationship is not trustworthy, so
                # retry cleanup must not close either side or release the token.
                with self._lock:
                    self._unresolved.append({
                        "kind": "job_invalid_acquisition",
                        "resource": job,
                        "acquisition": acquisition,
                        "reason": invalid_reason,
                        "handle_alias": True,
                    })
                if transfer_error is not None and not isinstance(transfer_error, Exception):
                    raise transfer_error
                raise GatewayHostError(
                    "Job factory returned an invalid acquisition token; resource quarantined"
                )
        else:
            acquisition = ResourceAcquisition(job, "adapter")
        try:
            handle = self._handle_value(job.handle)
        except Exception as exc:
            with self._lock:
                self._unresolved.append({
                    "kind": "job_acquisition", "resource": acquisition,
                    "reason": "Job factory returned an invalid handle",
                    "handle_alias": False,
                })
            raise GatewayHostError("Job Object returned an invalid handle; resource quarantined") from exc
        if handle <= 0:
            with self._lock:
                self._unresolved.append({
                    "kind": "job_acquisition", "resource": acquisition,
                    "reason": "Job factory returned a non-positive handle",
                    "handle_alias": False,
                })
            raise GatewayHostError("Job Object returned an invalid handle; resource quarantined")
        with self._lock:
            if handle in self._jobs:
                self._unresolved.append({
                    "kind": "job_acquisition", "resource": acquisition,
                    "reason": "Job factory returned an already-owned handle",
                    "handle_alias": True,
                })
                raise GatewayHostError("duplicate Job Object handle; alias quarantined")
            self._jobs[handle] = job
            self._job_acquisitions[handle] = acquisition
        return handle

    def unresolved_resource_count(self) -> int:
        with self._lock:
            return len(self._unresolved)

    def _pipe_operation_api(self, operation: OverlappedOperationBundle):
        if operation.operation == "connect":
            return self._connection_api
        transport = self._pipe_transport()
        return getattr(transport, "_api", None)

    def _drain_quarantined_pipe_operation(self, operation: OverlappedOperationBundle) -> bool:
        """One nonblocking completion query; never infer completion from cancellation."""
        if not operation.kernel_submitted:
            operation.mark_terminal("completion_observed")
            return True
        api = self._pipe_operation_api(operation)
        if api is None or not hasattr(api, "get_result"):
            return False
        success, _count, error = api.get_result(operation.pipe.pipe_handle, operation.overlapped, False)
        from .windows_pipe_transport import ERROR_IO_PENDING, ERROR_OPERATION_ABORTED
        if success or error == ERROR_OPERATION_ABORTED:
            operation.mark_terminal("drained", 0 if success else error)
            return True
        if error == ERROR_IO_PENDING:
            return False
        operation.last_error = int(error)
        return False

    def _close_quarantined_pipe_event(self, operation: OverlappedOperationBundle) -> bool:
        api = self._pipe_operation_api(operation)
        if api is None or not hasattr(api, "close_handle"):
            return False
        return api.close_handle(operation.event_handle) is True

    def retry_unresolved_resource_cleanup(self) -> int:
        """Run one serialized maintenance pass; never lose interrupted ownership records."""
        if not self._unresolved_cleanup_lock.acquire(blocking=False):
            with self._lock:
                unresolved = len(self._unresolved) + self._unresolved_cleanup_inflight
            return (unresolved + len(self._pipe_quarantine.snapshot())
                    + len(self._pipe_quarantine.partial_snapshot()))
        try:
            return self._retry_unresolved_resource_cleanup_locked()
        finally:
            self._unresolved_cleanup_lock.release()

    def _retry_unresolved_resource_cleanup_locked(self) -> int:
        """Retry only resources with unambiguous ownership; retain all unknowns."""
        self._pipe_quarantine.retry_pending(
            self._drain_quarantined_pipe_operation,
            self._close_quarantined_pipe_event,
            max_operations=32,
        )
        self._pipe_quarantine.retry_partial_pending(max_operations=32)
        remaining = []
        with self._lock:
            pending = list(self._unresolved)
            self._unresolved.clear()
            self._unresolved_cleanup_inflight = len(pending)
        for index, item in enumerate(pending):
            resource = item["resource"]
            confirmed = False
            if item.get("handle_alias") or item.get("stream_close_unknown"):
                # Aliased handles and streams with uncertain close outcomes have
                # no safe automatic retry path; retain their complete owner record.
                remaining.append(item)
                continue
            try:
                if item["kind"] == "partial_process":
                    confirmed = self._launcher.cleanup_partial_result(resource) is True
                elif item["kind"] == "process":
                    native = getattr(resource, "_native", None)
                    acquisition = getattr(native, "_resource_acquisition", None)
                    ph = getattr(native, "process_handle", None)
                    th = getattr(native, "thread_handle", None)
                    if (native is not None and type(ph) is int and ph > 0
                            and type(th) is int and th > 0 and ph != th):
                        confirmed = self._launcher.terminate_and_close(native)
                    else:
                        resource.kill()
                        resource.wait(timeout=1.0)
                        # No proof that all native handles were released.
                        confirmed = False
                    if confirmed:
                        for name in ("stdin", "stdout"):
                            stream = getattr(resource, name, None)
                            if stream is not None:
                                stream.close()
                        if acquisition is not None and getattr(acquisition, "owner", None) == "adapter":
                            acquisition.release("adapter")
                elif item["kind"] == "pipe_partial_acquisition":
                    token = item.get("acquisition")
                    bundle = resource
                    if (token is not None and token.resource is bundle and not token.released
                            and token.owner != "adapter"):
                        token.transfer(token.owner, "adapter")
                    api = item.get("api") or getattr(bundle, "api", None)
                    handle = getattr(bundle, "pipe_handle", None)
                    if api is not None and type(handle) is int and handle > 0:
                        confirmed = api.close(handle) is True
                        if confirmed and token is not None and not token.released:
                            token.release(token.owner)
                elif item["kind"] == "pipe_bundle_construction_failed":
                    raw = resource
                    api = raw.get("api") if isinstance(raw, dict) else None
                    handle = raw.get("handle") if isinstance(raw, dict) else None
                    confirmed = api is not None and type(handle) is int and api.close(handle) is True
                    token = item.get("acquisition")
                    if confirmed and token is not None and not token.released:
                        token.release(token.owner)
                elif item["kind"] == "pipe_token_release_after_close":
                    token = item.get("acquisition")
                    if token is not None and not token.released:
                        # Native close was already positively confirmed in the
                        # earlier pass; retrying this token-only retirement does
                        # not repeat a native HANDLE operation.
                        try:
                            token.release(token.owner)
                            confirmed = True
                        except Exception:
                            confirmed = False
                elif item["kind"] == "job_acquisition":
                    job = resource.resource
                    if hasattr(job, "close_handle_confirmed"):
                        confirmed = job.close_handle_confirmed() is True
                    elif hasattr(job, "close"):
                        confirmed = job.close() is True
                    if confirmed:
                        # Native Job close is a separate irreversible commit.
                        # Convert the recovery record before token release so
                        # retries can never issue CloseHandle a second time.
                        item["kind"] = "job_token_release_after_close"
                        item["acquisition"] = resource
                        if resource.owner == "adapter" and not resource.released:
                            resource.release("adapter")
                        confirmed = resource.released or resource.owner != "adapter"
                elif item["kind"] == "job_token_release_after_close":
                    token = item.get("acquisition")
                    if token is not None and not token.released and token.owner == "adapter":
                        token.release("adapter")
                    confirmed = token is None or token.released or token.owner != "adapter"
            except BaseException as exc:
                if item.get("kind") == "job_token_release_after_close":
                    # The native Job close was positively committed in an earlier
                    # step. A token-release exception must retain a token-only
                    # retry record; it must not be reclassified as native HANDLE
                    # uncertainty or cause another CloseHandle.
                    remaining.append(item)
                    if not isinstance(exc, Exception):
                        remaining.extend(pending[index + 1:])
                        with self._lock:
                            self._unresolved.extend(remaining)
                            self._unresolved_cleanup_inflight = 0
                        raise
                    continue
                # Any exception from a cleanup callback leaves the native side
                # effect uncertain, not only KeyboardInterrupt/SystemExit. A
                # CloseHandle may have succeeded before OSError/RuntimeError was
                # raised. Only an explicit False is a retryable definite failure.
                uncertain = dict(item)
                uncertain["handle_alias"] = True
                uncertain["reason"] = str(item.get("reason", "cleanup")) + "; exception with unknown native outcome"
                remaining.append(uncertain)
                if not isinstance(exc, Exception):
                    # Preserve interruption semantics, but never lose later work.
                    remaining.extend(pending[index + 1:])
                    with self._lock:
                        self._unresolved.extend(remaining)
                        self._unresolved_cleanup_inflight = 0
                    raise
                # Ordinary exceptions are contained as quarantined unknowns;
                # continue processing independent pending resources.
                continue
            if not confirmed:
                remaining.append(item)
        with self._lock:
            self._unresolved.extend(remaining)
            self._unresolved_cleanup_inflight = 0
            return (len(self._unresolved) + len(self._pipe_quarantine.snapshot())
                    + len(self._pipe_quarantine.partial_snapshot()))

    def assign_process_to_job(self, job_handle: int, process_handle: int) -> None:
        with self._lock:
            job = self._jobs.get(job_handle)
            state = next((v for v in self._workers.values() if v.worker.process_handle == process_handle), None)
        if job is None or state is None:
            raise GatewayHostError("Job or Worker process handle is not owned by this adapter")
        if state.job_handle:
            raise GatewayHostError("Worker is already assigned to a Job Object")
        job.assign_handle(process_handle)
        state.job_handle = job_handle

    def create_session_pipe(self, pipe_name: str, service_sid: str) -> int:
        api = self._pipes()
        handle = api.create_server_pipe(pipe_name, service_sid)
        bundle = None
        handle_alias = False
        try:
            bundle = PipeResourceBundle(handle, api)
            bundle.acquisition.transfer("connection", "adapter")
            with self._lock:
                if handle in self._pipe_bundles:
                    self._unresolved.append({"kind": "pipe_duplicate_handle", "resource": bundle,
                                             "acquisition": bundle.acquisition, "handle_alias": True})
                    handle_alias = True
                    raise GatewayHostError("duplicate Pipe handle registration; candidate quarantined")
                self._pipe_bundles[handle] = bundle
            return handle
        except BaseException as exc:
            if handle_alias:
                raise
            if bundle is not None:
                token = bundle.acquisition
                try:
                    closed = api.close(handle) is True
                except BaseException as close_exc:
                    # Close may have taken effect before the wrapper raised.
                    # Keep the original bundle/token and prohibit automatic
                    # CloseHandle retry for every exceptional outcome.
                    with self._lock:
                        self._unresolved.append({"kind": "pipe_partial_acquisition", "resource": bundle,
                            "acquisition": token, "api": api, "handle_alias": True,
                            "reason": "initial Pipe close raised; native outcome unknown"})
                    if not isinstance(close_exc, Exception):
                        raise
                    raise PartialPipeAcquisitionError(
                        "Pipe handle cleanup raised after acquisition; outcome quarantined as unknown",
                        token, bundle,
                    ) from close_exc
                if closed:
                    # The handle was created by this Adapter call and its
                    # closure is positively confirmed. Retire the token using
                    # its actual current owner even if transfer itself failed.
                    if token is not None and token.resource is bundle and not token.released:
                        try:
                            token.release(token.owner)
                        except Exception:
                            with self._lock:
                                self._unresolved.append({"kind": "pipe_token_release_after_close", "resource": bundle,
                                    "acquisition": token, "api": api, "handle_alias": False})
                else:
                    with self._lock:
                        if not any(item.get("resource") is bundle for item in self._unresolved):
                            self._unresolved.append({"kind": "pipe_partial_acquisition", "resource": bundle,
                                "acquisition": token, "api": api, "handle_alias": False})
                    raise PartialPipeAcquisitionError(
                        "Pipe handle acquired but cleanup was not confirmed; bundle retained",
                        token, bundle,
                    ) from exc
            else:
                raw = {"handle": handle, "api": api}
                token = PipeResourceAcquisition(raw, "adapter")
                with self._lock:
                    self._unresolved.append({"kind": "pipe_bundle_construction_failed", "resource": raw,
                        "acquisition": token, "handle_alias": False})
                raise PartialPipeAcquisitionError(
                    "Pipe bundle construction failed after native handle acquisition; raw handle retained",
                    token, raw,
                ) from exc
            raise

    def prepare_pipe_connection(self, pipe_handle: int) -> Any:
        with self._lock:
            bundle = self._pipe_bundles.get(pipe_handle)
        if bundle is None:
            raise GatewayHostError("Pipe handle is not owned by this adapter")
        connection = self._connection(pipe_handle, bundle)
        connection._pipe_bundle = bundle
        connection._quarantine_registry = self._pipe_quarantine
        transport = self._pipe_transport()
        if hasattr(transport, "_quarantine_registry"):
            transport._quarantine_registry = self._pipe_quarantine
        if hasattr(transport, "_pipe_bundles"):
            with transport._pipe_bundles_lock:
                transport._pipe_bundles[pipe_handle] = bundle
        return connection

    def resume_worker(self, thread_handle: int) -> None:
        with self._lock:
            state = next((v for v in self._workers.values() if v.worker.thread_handle == thread_handle), None)
        if state is None or state.resumed:
            raise GatewayHostError("Worker primary thread is not owned or already resumed")
        self._launcher.resume(state.process._native)
        state.resumed = True

    def connect_session_pipe(self, connection: Any) -> None:
        connection.connect_server(timeout_seconds=5.0)

    def authenticate_pipe_peers(
        self, pipe_handle: int, connection: Any, pipe_name: str,
        worker_pid: int, gateway_pid: int, service_sid: str,
    ) -> str:
        state = self._process_state_by_pid(worker_pid)
        if not state.resumed or state.request_sent or state.request_send_outcome_unknown:
            raise GatewayHostError("Worker is not ready for its one-time authenticated request")
        from .windows_worker_pipe_client import authenticate_gateway_worker_on_pipe
        session = authenticate_gateway_worker_on_pipe(
            pipe_handle=pipe_handle, connection=connection, pipe_name=pipe_name,
            expected_worker_pid=worker_pid, gateway_pid=gateway_pid, service_sid=service_sid,
            pipe_api=self._pipes(), identity_api=self._identity(), transport=self._pipe_transport(),
        )
        payload = json.dumps(
            {"arguments": state.arguments}, ensure_ascii=False,
            separators=(",", ":"), allow_nan=False,
        ).encode("utf-8") + b"\n"
        if len(payload) > self._max_request:
            raise GatewayHostError("Worker request exceeds the configured byte limit")
        stream = state.process.stdin
        if stream is None or stream.closed:
            raise GatewayHostError("Worker stdin is unavailable")
        # Retain the authenticated session before the first potentially partial
        # write. Any write/flush/close exception makes delivery ambiguous: never
        # replay the one-time request on the same Worker.
        state.pipe_session = session
        try:
            stream.write(payload)
            stream.flush()
            try:
                stream.close()
            except BaseException:
                state.stream_close_outcome_unknown.add("stdin")
                state.request_send_outcome_unknown = True
                raise
        except BaseException:
            state.request_send_outcome_unknown = True
            raise
        state.request_sent = True
        reader = threading.Thread(target=self._drain_worker_output, args=(state,), daemon=True)
        state.reader_thread = reader
        reader.start()
        return session.request_id

    def _drain_worker_output(self, state: _WorkerState) -> None:
        stream = state.process.stdout
        limit = self._max_output * 6 + 4096
        try:
            if stream is None:
                state.output_error = "Worker stdout is unavailable"
                return
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                remaining = limit - len(state.output)
                if remaining > 0:
                    state.output.extend(chunk[:remaining])
                if len(chunk) > remaining and state.output_error is None:
                    state.output_error = "Worker output exceeded the configured byte limit"
                    if state.job_handle:
                        with self._lock:
                            job = self._jobs.get(state.job_handle)
                        if job is not None:
                            try: job.terminate(1)
                            except Exception: pass
                    else:
                        try: state.process.kill()
                        except Exception: pass
        except Exception:
            state.output_error = "Worker output could not be drained"
        finally:
            state.reader_done.set()

    def wait_worker_result(self, worker: SuspendedWorker, timeout_seconds: int) -> dict[str, Any]:
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 30:
            raise ValueError("timeout_seconds must be 1 to 30")
        state = self._process_state(worker)
        if not state.request_sent:
            raise GatewayHostError("Worker request has not been authenticated and sent")
        if not state.reader_done.wait(timeout_seconds):
            try:
                if state.job_handle:
                    with self._lock:
                        job = self._jobs.get(state.job_handle)
                    if job is not None: job.terminate(1)
                else:
                    state.process.kill()
            except Exception:
                pass
            state.reader_done.wait(1.0)
            raise TimeoutError("Worker execution deadline exceeded")
        try:
            state.process.wait(timeout=1.0)
        except Exception as exc:
            raise GatewayHostError("Worker process exit could not be confirmed") from exc
        if state.output_error:
            raise GatewayHostError(state.output_error)
        try:
            from .isolated_worker import _strict_json_loads
            response = _strict_json_loads(bytes(state.output).decode("utf-8"))
        except Exception as exc:
            raise GatewayHostError("Worker returned an invalid response frame") from exc
        if not isinstance(response, dict):
            raise GatewayHostError("Worker response must be an object")
        if response.get("status") == "success" and set(response) == {"status", "output"}:
            if not isinstance(response["output"], str) or len(response["output"]) > self._max_output:
                raise GatewayHostError("Worker response output is invalid")
            return response
        if response.get("status") == "failed" and set(response) == {"status", "error_type", "output"}:
            if (not isinstance(response["error_type"], str) or len(response["error_type"]) > 64
                    or response["output"] != ""):
                raise GatewayHostError("Worker failure response is invalid")
            return response
        raise GatewayHostError("Worker response schema is not recognized")

    def _process_state_by_pid(self, pid: int) -> _WorkerState:
        with self._lock:
            state = self._workers.get(pid)
        if state is None:
            raise GatewayHostError("Worker PID is not owned by this adapter")
        return state

    def terminate_worker(self, worker: SuspendedWorker) -> bool:
        state = self._process_state(worker)
        if state.job_handle:
            with self._lock:
                job = self._jobs.get(state.job_handle)
            return bool(job and job.terminate(1))
        try:
            state.process.kill()
            state.process.wait(timeout=1.0)
            return True
        except Exception:
            return False

    def query_job_active_processes(self, job_handle: int) -> int:
        with self._lock:
            job = self._jobs.get(job_handle)
        if job is None:
            raise GatewayHostError("Job Object handle is not owned by this adapter")
        return job.active_processes()

    def disconnect_pipe(self, connection: Any) -> bool:
        state = getattr(connection, "state", None)
        with self._lock:
            bundle = next((item for item in self._pipe_bundles.values() if item is getattr(connection, "_pipe_bundle", None)), None)
        if bundle is None:
            return False
        # Fence new I/O atomically before checking active/quarantined operations.
        # A first call may return False while existing I/O drains; a later retry is safe.
        quiescent = bundle.request_close()
        if (not quiescent or self._pipe_quarantine.for_pipe(bundle.pipe_handle)):
            return False
        if state == "connected":
            connection.disconnect_server()
            return connection.state == "disconnected"
        if state in {"created", "failed", "disconnected", "closed"}:
            return True
        return False

    def close_pipe(self, pipe_handle: int, connection: Any = None) -> bool:
        with self._lock:
            bundle = self._pipe_bundles.get(pipe_handle)
        if bundle is None:
            return False
        # Atomically fence new I/O before checking active and quarantined work.
        # If an operation is already in flight, it retains the parent Pipe until
        # maintenance observes terminal completion and closes its Event.
        quiescent = bundle.request_close()
        if (not quiescent or self._pipe_quarantine.for_pipe(pipe_handle)):
            for operation in tuple(bundle.unresolved_operations.values()):
                token = operation.acquisition
                if token is not None and not token.released and token.owner != "adapter":
                    try:
                        token.transfer(token.owner, "adapter")
                    except Exception:
                        return False
            return False
        try:
            # Native handle closure is irreversible. If a prior attempt
            # reached that point but token retirement failed, retry the
            # ledger step without issuing a second CloseHandle.
            if bundle.state != "closed":
                if connection is not None:
                    connection.close_server_handle()
                    if getattr(connection, "state", None) != "closed":
                        return False
                    bundle.mark_closed()
                else:
                    if not bundle.begin_native_close():
                        return False
                    try:
                        native_closed = self._pipes().close(pipe_handle) is True
                    except BaseException:
                        # CloseHandle may have taken effect before the wrapper
                        # raised. Preserve the owner and prohibit a retry.
                        bundle.mark_native_close_unknown()
                        raise
                    bundle.finish_native_close(native_closed)
                    if not native_closed:
                        return False
            elif connection is not None and getattr(connection, "state", None) != "closed":
                return False
            token = bundle.acquisition
            if token is not None and not token.released and token.owner == "adapter":
                token.release("adapter")
            with self._lock:
                self._pipe_bundles.pop(pipe_handle, None)
            return True
        except Exception:
            return False

    def close_job(self, job_handle: int) -> bool:
        with self._lock:
            close_lock = self._job_close_locks.setdefault(job_handle, threading.Lock())
        if not close_lock.acquire(blocking=False):
            return False
        try:
            return self._close_job_locked(job_handle)
        finally:
            close_lock.release()

    def _close_job_locked(self, job_handle: int) -> bool:
        with self._lock:
            if job_handle in self._job_close_unknown:
                return False
            job = self._jobs.get(job_handle)
            acquisition = self._job_acquisitions.get(job_handle)
            native_close_committed = job_handle in self._job_close_committed
        if job is None:
            return True
        if not native_close_committed:
            try:
                closed = job.close_handle_confirmed() is True
            except BaseException:
                # The native close may have taken effect before Python observed the
                # exception. Retain the Job and acquisition token, but never issue a
                # second CloseHandle against a possibly recycled numeric HANDLE.
                with self._lock:
                    self._job_close_unknown.add(job_handle)
                raise
            if not closed:
                return False
            # Commit native retirement before attempting the independently
            # fallible acquisition-token release.
            with self._lock:
                self._job_close_committed.add(job_handle)
        if (acquisition is not None and acquisition.owner == "adapter"
                and not acquisition.released):
            # If release fails before commit, retry only this ledger step. If it
            # commits then raises, released=True lets the next call finish pop.
            try:
                acquisition.release("adapter")
            except Exception:
                # Keep both registry references and the native-close commit so
                # maintenance retries only token retirement, never CloseHandle.
                return False
        with self._lock:
            self._jobs.pop(job_handle, None)
            self._job_acquisitions.pop(job_handle, None)
            self._job_close_committed.discard(job_handle)
        return True

    def close_worker_handles(self, worker: SuspendedWorker) -> bool:
        state = self._process_state(worker)
        # Serialize the entire close/retire transaction. A second shutdown or
        # maintenance caller must not race the same numeric native handles.
        if not state.close_lock.acquire(blocking=False):
            return False
        try:
            return self._close_worker_handles_locked(worker, state)
        finally:
            state.close_lock.release()

    def _close_worker_handles_locked(self, worker: SuspendedWorker, state: _WorkerState) -> bool:
        process = state.process
        # A stream close that raised may already have closed its underlying OS
        # pipe. Preserve the entire Worker ownership record and never retry it.
        native = getattr(process, "_native", None)
        if (
            state.stream_close_outcome_unknown
            or state.process_handle_close_outcome_unknown
            or getattr(process, "_thread_handle_close_outcome_unknown", False)
            or getattr(native, "thread_handle_close_outcome_unknown", False)
        ):
            return False
        try:
            # Never close stdout while the bounded reader thread may still be
            # using it; keep all native resources reachable if the drain stalls.
            if state.reader_thread is not None:
                if not state.reader_done.wait(1.0):
                    return False
                state.reader_thread.join(timeout=0.1)
                if state.reader_thread.is_alive():
                    return False
            if process._native.thread_handle:
                process.close_thread_handle()
            for stream_name in ("stdin", "stdout"):
                stream = getattr(process, stream_name, None)
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except BaseException:
                        state.stream_close_outcome_unknown.add(stream_name)
                        raise
            native_handle = getattr(process, "_handle", None)
            if native_handle is not None and not getattr(native_handle, "closed", False):
                try:
                    native_handle.Close()
                except BaseException:
                    state.process_handle_close_outcome_unknown = True
                    raise
            acquisition = getattr(process._native, "_resource_acquisition", None)
            if (acquisition is not None and acquisition.owner == "adapter"
                    and not acquisition.released):
                acquisition.release("adapter")
        except Exception:
            return False
        with self._lock:
            self._workers.pop(worker.pid, None)
        return True

