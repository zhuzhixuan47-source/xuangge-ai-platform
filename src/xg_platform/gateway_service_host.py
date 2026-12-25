"""Offline Gateway Service Host / Guardian orchestration contract.

This module deliberately contains no SCM registration and no concrete Win32
process/pipe adapter. It enforces lifecycle ordering against an injected API;
production activation remains impossible until a separately reviewed adapter
and service installation are supplied.
"""
from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Protocol, Mapping, Any

from .worker_handler_registry import STATIC_HANDLER_REGISTRY
from .windows_named_pipe import build_session_pipe_name, validate_session_pipe_name
from .windows_service_identity import ServiceIdentity, ServiceIdentityError, validate_service_sid


class GatewayHostError(RuntimeError):
    pass


class WorkerLifecycle(str, Enum):
    PREPARING = "preparing"
    RUNNING = "running"
    COMPLETING = "completing"
    QUARANTINED = "quarantined"
    CLOSED = "closed"


@dataclass(frozen=True)
class WorkerBootstrap:
    request_id: str
    pipe_name: str
    gateway_pid: int
    service_sid: str

    @property
    def environment(self) -> Mapping[str, str]:
        # Only non-secret rendezvous coordinates are passed to the suspended child.
        return MappingProxyType({
            "XG_WORKER_PIPE_NAME": self.pipe_name,
            "XG_GATEWAY_PID": str(self.gateway_pid),
        })

    def __post_init__(self) -> None:
        expected = build_session_pipe_name(self.request_id)
        validate_session_pipe_name(self.pipe_name)
        if self.pipe_name != expected:
            raise GatewayHostError("Worker bootstrap Pipe name is not bound to its request ID")
        if type(self.gateway_pid) is not int or self.gateway_pid <= 0:
            raise GatewayHostError("Worker bootstrap Gateway PID is invalid")
        if validate_service_sid(self.service_sid) != self.service_sid:
            raise GatewayHostError("Worker bootstrap service SID is invalid")


@dataclass(frozen=True)
class SuspendedWorker:
    pid: int
    process_handle: int
    thread_handle: int


@dataclass
class GuardianRecord:
    request_id: str
    handler_id: str
    worker: SuspendedWorker
    job_handle: int
    pipe_handle: int
    pipe_name: str
    state: WorkerLifecycle
    handshake_request_id: str | None = None
    reason: str = ""
    termination_confirmed: bool = False
    worker_handles_closed: bool = False
    pipe_connection: Any = None
    pipe_disconnected: bool = False


@dataclass(frozen=True)
class WorkerLaunchResult:
    """Safe public launch receipt; never transfers Guardian resource ownership."""

    request_id: str
    handler_id: str
    worker_pid: int
    pipe_name: str
    state: WorkerLifecycle


@dataclass(frozen=True)
class GuardianSnapshot:
    """Immutable, handle-free view of a Worker retained by the Guardian."""

    request_id: str
    handler_id: str
    worker_pid: int
    pipe_name: str
    state: WorkerLifecycle
    reason: str
    termination_confirmed: bool
    worker_handles_closed: bool
    pipe_handle_pending: bool
    job_handle_pending: bool
    pipe_disconnected: bool


class GatewayHostApi(Protocol):
    """All methods are narrow adapter calls; no generic command execution."""
    def current_process_id(self) -> int: ...
    def resolve_service_sid(self) -> str: ...
    def process_has_sid(self, process_id: int, sid: str) -> bool: ...
    def create_worker_suspended(self, handler_id: str, arguments: dict[str, Any], bootstrap: WorkerBootstrap) -> SuspendedWorker: ...
    def verify_worker_suspended(self, worker: SuspendedWorker) -> bool: ...
    def create_kill_on_close_job(self) -> int: ...
    def assign_process_to_job(self, job_handle: int, process_handle: int) -> None: ...
    def create_session_pipe(self, pipe_name: str, service_sid: str) -> int: ...
    def prepare_pipe_connection(self, pipe_handle: int) -> Any: ...
    def resume_worker(self, thread_handle: int) -> None: ...
    def connect_session_pipe(self, connection: Any) -> None: ...
    def authenticate_pipe_peers(self, pipe_handle: int, connection: Any, pipe_name: str, worker_pid: int, gateway_pid: int, service_sid: str) -> str: ...
    def terminate_worker(self, worker: SuspendedWorker) -> bool: ...
    def query_job_active_processes(self, job_handle: int) -> int: ...
    def disconnect_pipe(self, connection: Any) -> bool: ...
    def close_pipe(self, pipe_handle: int, connection: Any = None) -> bool: ...
    def close_job(self, job_handle: int) -> bool: ...
    def close_worker_handles(self, worker: SuspendedWorker) -> bool: ...
    def wait_worker_result(self, worker: SuspendedWorker, timeout_seconds: int) -> dict[str, Any]: ...


class GatewayServiceHost:
    """Owns Job handles and refuses to resume a Worker before containment."""

    def __init__(self, api: GatewayHostApi, *, allowed_handlers: Mapping[str, tuple[str, str]] | None = None) -> None:
        self._api = api
        expected = dict(STATIC_HANDLER_REGISTRY)
        supplied = expected if allowed_handlers is None else dict(allowed_handlers)
        if not supplied or any(expected.get(key) != value for key, value in supplied.items()):
            raise GatewayHostError("handler allowlist must be a non-empty subset of the closed static registry")
        self._handlers = MappingProxyType(supplied)
        self._identity = ServiceIdentity()
        self._service_sid: str | None = None
        self._gateway_pid: int | None = None
        self._records: dict[str, GuardianRecord] = {}
        self._lock = threading.RLock()
        self._cleanup_lock = threading.Lock()
        # Serialize launch/completion against shutdown so no Worker can appear
        # after the shutdown snapshot and no completion can race teardown.
        self._lifecycle_lock = threading.RLock()
        self._shutdown_requested = False

    def establish_service_identity(self) -> tuple[int, str]:
        try:
            pid = self._api.current_process_id()
            if type(pid) is not int or pid <= 0:
                raise ServiceIdentityError("invalid Gateway process ID")
            sid = validate_service_sid(self._api.resolve_service_sid())
            self._identity.assert_process_is_service(pid, sid, self._api)
        except Exception as exc:
            raise GatewayHostError("Gateway process is not running under the pinned service identity") from exc
        with self._lock:
            if self._gateway_pid is not None and (self._gateway_pid != pid or self._service_sid != sid):
                raise GatewayHostError("Gateway service identity changed during host lifetime")
            self._gateway_pid, self._service_sid = pid, sid
        return pid, sid

    def launch_worker(self, handler_id: str, arguments: dict[str, Any]) -> WorkerLaunchResult:
        with self._lifecycle_lock:
            with self._lock:
                if self._shutdown_requested:
                    raise GatewayHostError("Gateway host is shutting down")
            return self._launch_worker_locked(handler_id, arguments)

    def _launch_worker_locked(self, handler_id: str, arguments: dict[str, Any]) -> WorkerLaunchResult:
        if handler_id not in self._handlers:
            raise GatewayHostError("handler is not in the service allowlist")
        if not isinstance(arguments, dict):
            raise GatewayHostError("worker arguments must be an object")
        with self._lock:
            if self._gateway_pid is None or self._service_sid is None:
                raise GatewayHostError("service identity must be established before Worker launch")
            gateway_pid, service_sid = self._gateway_pid, self._service_sid
        request_id = uuid.uuid4().hex
        pipe_name = build_session_pipe_name(request_id)
        bootstrap = WorkerBootstrap(request_id, pipe_name, gateway_pid, service_sid)
        worker = None
        job_handle = None
        pipe_handle = None
        pipe_connection = None
        record = None
        try:
            worker = self._api.create_worker_suspended(handler_id, dict(arguments), bootstrap)
            if (not isinstance(worker, SuspendedWorker) or type(worker.pid) is not int or worker.pid <= 0
                    or type(worker.process_handle) is not int or worker.process_handle <= 0
                    or type(worker.thread_handle) is not int or worker.thread_handle <= 0):
                raise GatewayHostError("suspended Worker creation returned invalid process handles")
            if self._api.verify_worker_suspended(worker) is not True:
                raise GatewayHostError("Worker primary thread is not confirmed suspended")
            job_handle = self._api.create_kill_on_close_job()
            if type(job_handle) is not int or job_handle <= 0:
                raise GatewayHostError("Job Object creation failed")
            self._api.assign_process_to_job(job_handle, worker.process_handle)
            pipe_handle = self._api.create_session_pipe(pipe_name, service_sid)
            if type(pipe_handle) is not int or pipe_handle <= 0:
                raise GatewayHostError("protected session Pipe creation failed")
            # Allocate and retain the connection object before the child can run.
            pipe_connection = self._api.prepare_pipe_connection(pipe_handle)
            if pipe_connection is None:
                raise GatewayHostError("Pipe connection preparation failed")
            # ConnectNamedPipe must be initiated only after the suspended Worker resumes.
            self._api.resume_worker(worker.thread_handle)
            self._api.connect_session_pipe(pipe_connection)
            handshake_request_id = self._api.authenticate_pipe_peers(
                pipe_handle, pipe_connection, pipe_name, worker.pid, gateway_pid, service_sid
            )
            if not isinstance(handshake_request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", handshake_request_id):
                raise GatewayHostError("Pipe handshake did not return a valid one-use request ID")
            record = GuardianRecord(
                request_id, handler_id, worker, job_handle, pipe_handle, pipe_name,
                WorkerLifecycle.RUNNING, handshake_request_id=handshake_request_id,
                pipe_connection=pipe_connection, pipe_disconnected=False,
            )
            with self._lock:
                self._records[request_id] = record
            return WorkerLaunchResult(
                request_id=record.request_id,
                handler_id=record.handler_id,
                worker_pid=record.worker.pid,
                pipe_name=record.pipe_name,
                state=record.state,
            )
        except BaseException as exc:
            # A process-level interruption must not bypass the launch rollback.
            # Preserve the original exception and retain any resources whose
            # cleanup cannot be positively confirmed before propagating it.
            termination_confirmed = False
            pipe_remaining = pipe_handle or 0
            connection_disconnected = False
            job_remaining = job_handle or 0
            worker_handles_closed = worker is None
            if worker is not None:
                if job_handle is not None:
                    try:
                        self._api.terminate_worker(worker)
                    except BaseException:
                        pass
                    try:
                        active = self._api.query_job_active_processes(job_handle)
                        termination_confirmed = type(active) is int and active == 0
                    except BaseException:
                        termination_confirmed = False
                else:
                    try:
                        termination_confirmed = self._api.terminate_worker(worker) is True
                    except BaseException:
                        termination_confirmed = False

            cleanup_ok = termination_confirmed
            if termination_confirmed:
                if pipe_remaining:
                    try:
                        if pipe_connection is not None:
                            connection_disconnected = self._api.disconnect_pipe(pipe_connection) is True
                        else:
                            connection_disconnected = True
                        if connection_disconnected and self._api.close_pipe(pipe_remaining, pipe_connection) is True:
                            pipe_remaining = 0
                        else:
                            cleanup_ok = False
                    except BaseException:
                        cleanup_ok = False
                if job_remaining:
                    try:
                        if self._api.close_job(job_remaining) is True:
                            job_remaining = 0
                        else:
                            cleanup_ok = False
                    except BaseException:
                        cleanup_ok = False
                if worker is not None:
                    try:
                        worker_handles_closed = self._api.close_worker_handles(worker) is True
                        cleanup_ok = worker_handles_closed and cleanup_ok
                    except BaseException:
                        cleanup_ok = False
            if not cleanup_ok and worker is not None:
                record = GuardianRecord(
                    request_id=request_id, handler_id=handler_id, worker=worker,
                    job_handle=job_remaining, pipe_handle=pipe_remaining,
                    pipe_name=pipe_name, state=WorkerLifecycle.QUARANTINED,
                    reason="launch failed; OS cleanup could not be confirmed",
                    termination_confirmed=termination_confirmed,
                    worker_handles_closed=worker_handles_closed,
                    pipe_connection=pipe_connection,
                    pipe_disconnected=connection_disconnected,
                )
                with self._lock:
                    self._records[request_id] = record
            if isinstance(exc, Exception):
                raise GatewayHostError(
                    "Worker launch failed closed" + ("; resources quarantined" if not cleanup_ok else "")
                ) from exc
            # KeyboardInterrupt/SystemExit/GeneratorExit are propagated only
            # after the in-memory Guardian record has retained unresolved owners.
            raise

    def complete_worker(self, request_id: str, *, timeout_seconds: int = 30) -> dict[str, Any]:
        with self._lifecycle_lock:
            return self._complete_worker_locked(request_id, timeout_seconds=timeout_seconds)

    def _complete_worker_locked(self, request_id: str, *, timeout_seconds: int = 30) -> dict[str, Any]:
        """Wait for one authenticated Worker, then release all Guardian resources.

        A completed/failed Handler is never treated as resource-clean until the
        Job reports zero active processes and every Pipe/Job/process handle close
        has been confirmed. Unresolved resources remain QUARANTINED for retry.
        """
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 30:
            raise ValueError("timeout_seconds must be 1 to 30")
        with self._lock:
            record = self._records.get(request_id)
            if record is None or record.state is not WorkerLifecycle.RUNNING:
                raise GatewayHostError("Worker request is not in the running state")
            # Claim completion before waiting so a second caller cannot race cleanup.
            record.state = WorkerLifecycle.COMPLETING
        result = None
        execution_error = None
        interruption = None
        try:
            result = self._api.wait_worker_result(record.worker, timeout_seconds)
            if not isinstance(result, dict):
                raise GatewayHostError("Worker result is not a structured object")
        except BaseException as exc:
            if isinstance(exc, Exception):
                execution_error = exc
            else:
                # The wait outcome is unknown. Do not continue into native
                # cleanup; publish QUARANTINED before propagating the interrupt.
                interruption = exc

        if interruption is None:
            try:
                active = self._api.query_job_active_processes(record.job_handle)
                if type(active) is not int or active < 0:
                    raise GatewayHostError("Job active-process query returned an invalid count")
                if active != 0:
                    self._api.terminate_worker(record.worker)
                    active = self._api.query_job_active_processes(record.job_handle)
                with self._lock:
                    record.termination_confirmed = type(active) is int and active == 0
            except BaseException as exc:
                with self._lock:
                    record.termination_confirmed = False
                if isinstance(exc, Exception):
                    execution_error = execution_error or exc
                else:
                    interruption = exc

        with self._lock:
            record.reason = (
                "Worker execution failed; cleanup pending" if execution_error is not None
                else "Worker completion interrupted; cleanup pending" if interruption is not None
                else "Worker completed; cleanup pending"
            )
            record.state = WorkerLifecycle.QUARANTINED
        if interruption is not None:
            # Keep the record reachable and retryable before re-raising.
            raise interruption

        recovered, remaining = self.retry_quarantined_cleanup()
        if remaining:
            raise GatewayHostError("Worker finished but OS resources remain quarantined") from execution_error
        if execution_error is not None:
            raise GatewayHostError("Worker execution failed; cleanup was confirmed") from execution_error
        return result

    def retry_quarantined_cleanup(self) -> tuple[int, int]:
        """Serialize maintenance against lifecycle transitions and other cleanup passes."""
        # Lock order is always lifecycle -> cleanup. The RLock permits the
        # completion/shutdown owner to call this method reentrantly, while an
        # external maintenance caller fails fast during either transaction.
        if not self._lifecycle_lock.acquire(blocking=False):
            with self._lock:
                remaining = sum(r.state is WorkerLifecycle.QUARANTINED for r in self._records.values())
            return 0, remaining
        try:
            if not self._cleanup_lock.acquire(blocking=False):
                with self._lock:
                    remaining = sum(r.state is WorkerLifecycle.QUARANTINED for r in self._records.values())
                return 0, remaining
            try:
                return self._retry_quarantined_cleanup_locked()
            finally:
                self._cleanup_lock.release()
        finally:
            self._lifecycle_lock.release()

    def _retry_quarantined_cleanup_locked(self) -> tuple[int, int]:
        """Retry unresolved resources, finishing safe cleanup before propagating interrupts."""
        recovered = 0
        with self._lock:
            pending = tuple(self._records.items())
        for request_id, record in pending:
            if record.state is not WorkerLifecycle.QUARANTINED:
                continue

            interruption = None
            if not record.termination_confirmed:
                try:
                    if record.job_handle:
                        self._api.terminate_worker(record.worker)
                        active = self._api.query_job_active_processes(record.job_handle)
                        with self._lock:
                            record.termination_confirmed = type(active) is int and active == 0
                    else:
                        terminated = self._api.terminate_worker(record.worker) is True
                        with self._lock:
                            record.termination_confirmed = terminated
                except BaseException as exc:
                    with self._lock:
                        record.termination_confirmed = False
                    if not isinstance(exc, Exception):
                        interruption = exc

            if record.termination_confirmed:
                if record.pipe_handle:
                    try:
                        if not record.pipe_disconnected:
                            disconnected = self._api.disconnect_pipe(record.pipe_connection) is True
                            with self._lock:
                                record.pipe_disconnected = disconnected
                        if record.pipe_disconnected and self._api.close_pipe(record.pipe_handle, record.pipe_connection) is True:
                            with self._lock:
                                record.pipe_handle = 0
                    except BaseException as exc:
                        # A side-effect-then-interrupt leaves the handle unresolved.
                        # Continue with independent Job/Worker cleanup, but never
                        # claim the Pipe was disconnected or closed.
                        if not isinstance(exc, Exception) and interruption is None:
                            interruption = exc
                if record.job_handle:
                    try:
                        if self._api.close_job(record.job_handle) is True:
                            with self._lock:
                                record.job_handle = 0
                    except BaseException as exc:
                        if not isinstance(exc, Exception) and interruption is None:
                            interruption = exc
                if not record.worker_handles_closed:
                    try:
                        closed = self._api.close_worker_handles(record.worker) is True
                        with self._lock:
                            record.worker_handles_closed = closed
                    except BaseException as exc:
                        with self._lock:
                            record.worker_handles_closed = False
                        if not isinstance(exc, Exception) and interruption is None:
                            interruption = exc

            clean = (
                record.termination_confirmed
                and record.pipe_handle == 0
                and record.job_handle == 0
                and record.worker_handles_closed
            )
            if clean:
                with self._lock:
                    current = self._records.get(request_id)
                    if current is record:
                        del self._records[request_id]
                        recovered += 1

            # The record and every uncertain handle remain reachable before the
            # original process-level interruption is propagated to the caller.
            if interruption is not None:
                raise interruption
        with self._lock:
            remaining = sum(
                r.state is WorkerLifecycle.QUARANTINED
                for r in self._records.values()
            )
        return recovered, remaining

    def shutdown(self) -> tuple[int, int]:
        """Stop accepting Workers and make one bounded cleanup pass.

        Returns (recovered, remaining_quarantined). It is safe to call again:
        unresolved native resources stay recorded and are retried, while already
        confirmed-closed resources are not closed a second time.
        """
        with self._lifecycle_lock:
            with self._lock:
                self._shutdown_requested = True
                for record in self._records.values():
                    if record.state is WorkerLifecycle.RUNNING:
                        record.state = WorkerLifecycle.QUARANTINED
                        record.reason = "Gateway shutdown requested; Worker termination required"
            return self.retry_quarantined_cleanup()

    def snapshot(self) -> tuple[GuardianSnapshot, ...]:
        with self._lock:
            # Construct immutable scalar-only DTOs. Never return GuardianRecord,
            # SuspendedWorker, connection objects, or native handle values.
            return tuple(
                GuardianSnapshot(
                    request_id=record.request_id,
                    handler_id=record.handler_id,
                    worker_pid=record.worker.pid,
                    pipe_name=record.pipe_name,
                    state=record.state,
                    reason=record.reason,
                    termination_confirmed=record.termination_confirmed,
                    worker_handles_closed=record.worker_handles_closed,
                    pipe_handle_pending=bool(record.pipe_handle),
                    job_handle_pending=bool(record.job_handle),
                    pipe_disconnected=record.pipe_disconnected,
                )
                for record in self._records.values()
            )
