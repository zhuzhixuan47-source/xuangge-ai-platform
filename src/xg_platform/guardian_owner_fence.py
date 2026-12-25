"""Offline composition adapter: GuardianOwnerThread -> GuardianOwnerFence.

This is an in-process composition primitive only. It wires the existing owner
thread to an injected TPM/SQLite generation operation and the Guardian host
lease protocol. It does not implement Win32 mutexes, TPM access, SCM, IPC, or
process isolation. Never treat Python object encapsulation as a trust boundary.
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable

from .guardian_owner_thread import (
    GuardianOwnerThread, OwnerThreadError, OwnerThreadState,
    _create_owner_control_capability,
)


class GuardianOwnerFenceError(RuntimeError):
    """The owner fence cannot safely issue, validate, or release a lease."""


class GuardianOwnerFenceState(str, Enum):
    STOPPED = "STOPPED"
    ACQUIRING = "ACQUIRING"
    OWNED = "OWNED"
    RELEASING = "RELEASING"
    FENCED = "FENCED"
    UNKNOWN = "UNKNOWN"


_ID_RE = re.compile(r"^[0-9a-f]{32}$")


@dataclass(frozen=True)
class _LeaseSnapshot:
    guardian_instance_id: str
    owner_generation: int
    owner_instance_id: str


class _ReconciledGuardProxy:
    """Cache one abandoned-owner reconciliation across both composition layers."""

    __slots__ = ("_guard", "_lock", "_reconciled", "_reconcile_result")

    def __init__(self, guard: Any) -> None:
        self._guard = guard
        self._lock = threading.RLock()
        self._reconciled = False
        self._reconcile_result: Any = None

    def __getattr__(self, name: str) -> Any:
        if name == "reconcile_with_observer":
            method = getattr(self._guard, name, None)
            if not callable(method):
                raise AttributeError(name)
            return self._reconcile_once
        return getattr(self._guard, name)

    def _reconcile_once(self) -> Any:
        with self._lock:
            if self._reconciled:
                return self._reconcile_result
            method = getattr(self._guard, "reconcile_with_observer", None)
            if not callable(method):
                raise AttributeError("underlying guard has no trusted reconciliation")
            result = method()
            self._reconcile_result = result
            self._reconciled = True
            return result


class GuardianOwnerThreadFence:
    """Adapt the dedicated owner-thread queue to GuardianServiceHost's fence.

    acquire_guard returns the mutex/owner guard on the owner thread.
    acquire_generation(guard) MUST run all TPM/SQLite generation work using
    that exact guard and return an object with .record containing:
      owner_generation (positive int), guardian_instance_id (32 hex),
      owner_instance_id (32 hex).
    mark_release_intent(result) persists RELEASE_INTENT using the same store.

    The monotonic integer owner_generation remains the TPM/SQLite authority.
    guardian_instance_id is the unique 128-bit process-instance ID.
    owner_generation is the positive monotonic TPM/SQLite generation.
    """

    def __init__(
        self,
        *,
        acquire_guard: Callable[[], Any],
        acquire_generation: Callable[[Any], Any],
        mark_release_intent: Callable[[Any], None],
        command_timeout: float = 5.0,
        shutdown_timeout: float = 5.0,
        dispatch_handlers: dict[str, Callable[..., Any]] | None = None,
        claim_dispatch_intent: Callable[[str, int, str], bool] | None = None,
        start_dispatch_intent: Callable[[str, int, str], bool] | None = None,
        complete_dispatch_intent: Callable[[str, int, str], bool] | None = None,
    ) -> None:
        for name, callback in (
            ("acquire_guard", acquire_guard),
            ("acquire_generation", acquire_generation),
            ("mark_release_intent", mark_release_intent),
        ):
            if not callable(callback):
                raise TypeError(f"{name} must be callable")
        for name, value in (("command_timeout", command_timeout),
                            ("shutdown_timeout", shutdown_timeout)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} must be positive")
        self._acquire_guard = acquire_guard
        self._acquire_generation = acquire_generation
        self._mark_release_intent = mark_release_intent
        self._dispatch_handlers = dict(dispatch_handlers or {})
        if any(not isinstance(k,str) or not k or not callable(v) for k,v in self._dispatch_handlers.items()):
            raise TypeError("dispatch_handlers must be a name-to-callable mapping")
        callbacks=(claim_dispatch_intent,start_dispatch_intent,complete_dispatch_intent)
        if self._dispatch_handlers and not all(callable(value) for value in callbacks):
            raise TypeError("dispatch handlers require all three durable intent callbacks")
        if not self._dispatch_handlers and any(value is not None for value in callbacks):
            raise TypeError("dispatch intent callbacks require at least one dispatch handler")
        self._claim_dispatch_intent=claim_dispatch_intent
        self._start_dispatch_intent=start_dispatch_intent
        self._complete_dispatch_intent=complete_dispatch_intent
        self._command_timeout = float(command_timeout)
        self._shutdown_timeout = float(shutdown_timeout)
        self._lock = threading.RLock()
        self._state = GuardianOwnerFenceState.STOPPED
        self._owner_thread: GuardianOwnerThread | None = None
        self._lease_snapshot: _LeaseSnapshot | None = None
        self._generation_result: Any = None

    @property
    def state(self) -> GuardianOwnerFenceState:
        with self._lock:
            return self._state

    @property
    def owner_thread_state(self) -> OwnerThreadState | None:
        with self._lock:
            thread = self._owner_thread
        return None if thread is None else thread.state

    @property
    def owner_thread_alive(self) -> bool:
        with self._lock:
            thread = self._owner_thread
        return bool(thread and thread.worker_alive)

    @property
    def owner_thread(self) -> GuardianOwnerThread | None:
        """The exact live owner thread instance, for same-object Dispatcher composition."""
        with self._lock:
            return self._owner_thread

    @property
    def dispatch_capable(self) -> bool:
        return bool(self._dispatch_handlers)

    @staticmethod
    def _snapshot_generation(result: Any) -> _LeaseSnapshot:
        record = getattr(result, "record", None)
        owner_id = getattr(record, "owner_instance_id", None)
        guardian_id = getattr(record, "guardian_instance_id", None)
        generation = getattr(record, "owner_generation", None)
        if type(generation) is not int or generation < 1:
            raise GuardianOwnerFenceError("generation result has invalid monotonic owner_generation")
        if not isinstance(owner_id, str) or not _ID_RE.fullmatch(owner_id):
            raise GuardianOwnerFenceError("generation result has invalid owner_instance_id")
        if not isinstance(guardian_id, str) or not _ID_RE.fullmatch(guardian_id):
            raise GuardianOwnerFenceError("generation result has invalid guardian_instance_id")
        return _LeaseSnapshot(guardian_instance_id=guardian_id, owner_generation=generation, owner_instance_id=owner_id)

    def acquire(self):
        """One-shot (G-07): a fence that has left STOPPED (owned, fenced or
        unknown) can never acquire again in-process; build a new
        GuardianOwnerThreadFence (and CompositionRoot) after reconciliation.
        This intentionally differs from Host stop->start, which requires a
        fresh fence instance."""
        with self._lock:
            if self._state is not GuardianOwnerFenceState.STOPPED:
                raise GuardianOwnerFenceError(
                    f"owner fence is one-shot and cannot acquire from {self._state.value}; "
                    "create a new GuardianOwnerThreadFence after reconciliation")
            self._state = GuardianOwnerFenceState.ACQUIRING
            holder: dict[str, Any] = {}

            def acquire_guard_on_owner_thread():
                guard = _ReconciledGuardProxy(self._acquire_guard())
                holder["guard"] = guard
                return guard

            def acquire_generation_on_owner_thread():
                guard = holder.get("guard")
                if guard is None:
                    raise GuardianOwnerFenceError("owner guard was not captured on owner thread")
                result = self._acquire_generation(guard)
                snapshot = self._snapshot_generation(result)
                holder["result"] = result
                holder["snapshot"] = snapshot
                return snapshot

            def assert_owner_on_owner_thread():
                # GuardianOwnerThread checks the same guard immediately before
                # and after this handler. No native guard escapes the closure.
                return True

            def mark_release_intent_on_owner_thread():
                result = holder.get("result")
                if result is None:
                    raise GuardianOwnerFenceError("owner generation result is unavailable")
                self._mark_release_intent(result)
                return True

            lifecycle_handlers = {
                "acquire_generation": acquire_generation_on_owner_thread,
                "assert_owner": assert_owner_on_owner_thread,
                "mark_release_intent": mark_release_intent_on_owner_thread,
            }
            if set(lifecycle_handlers).intersection(self._dispatch_handlers):
                raise GuardianOwnerFenceError("dispatch handler collides with reserved lifecycle command")
            handlers = {**lifecycle_handlers, **self._dispatch_handlers}
            thread = GuardianOwnerThread(
                acquire_guard=acquire_guard_on_owner_thread,
                handlers=handlers,
                startup_timeout=self._command_timeout,
                shutdown_timeout=self._shutdown_timeout,
                claim_dispatch_intent=self._claim_dispatch_intent,
                start_dispatch_intent=self._start_dispatch_intent,
                complete_dispatch_intent=self._complete_dispatch_intent,
                dispatch_only=bool(self._dispatch_handlers),
                control_commands=(frozenset(lifecycle_handlers) if self._dispatch_handlers else frozenset()),
            )
            self._owner_thread = thread
            control = (_create_owner_control_capability(thread) if self._dispatch_handlers else thread)

        try:
            deadline = time.monotonic() + self._command_timeout
            thread.start()
            remaining = max(0.0, deadline - time.monotonic())
            result = control.submit("acquire_generation").result(timeout=remaining)
            snapshot = holder.get("snapshot")
            if snapshot is None or result != snapshot or thread.state is not OwnerThreadState.READY:
                raise GuardianOwnerFenceError("owner generation did not reach a stable READY state")
        except FutureTimeoutError as exc:
            with self._lock:
                self._state = GuardianOwnerFenceState.UNKNOWN
            # Do not cancel a committed TPM/SQLite operation or stop the owner
            # thread: the outcome is unknown and its guard must remain retained.
            raise GuardianOwnerFenceError("owner generation timed out; outcome UNKNOWN and thread retained") from exc
        except BaseException as exc:
            with self._lock:
                self._state = (GuardianOwnerFenceState.FENCED
                               if thread.state in {OwnerThreadState.FENCED, OwnerThreadState.OWNERSHIP_UNKNOWN}
                               else GuardianOwnerFenceState.UNKNOWN)
            raise GuardianOwnerFenceError("owner acquisition failed closed; thread retained") from exc

        with self._lock:
            self._lease_snapshot = snapshot
            self._generation_result = holder["result"]
            self._state = GuardianOwnerFenceState.OWNED
        return _GuardianOwnerLease(self, thread, snapshot, self._command_timeout,
                                   self._shutdown_timeout)

    def _assert_lease_current(self, thread: GuardianOwnerThread, snapshot: _LeaseSnapshot,
                              timeout: float) -> None:
        with self._lock:
            if (self._state is not GuardianOwnerFenceState.OWNED
                    or self._lease_snapshot != snapshot
                    or self._owner_thread is not thread):
                raise GuardianOwnerFenceError("owner lease is stale or fence is not OWNED")
        submitter = (_create_owner_control_capability(thread) if self._dispatch_handlers else thread)
        try:
            future = submitter.submit("assert_owner")
        except OwnerThreadError as exc:
            # G-07: a full queue / not-accepting submit is transient admission
            # failure, not ownership loss; do not permanently FENCE for it.
            if "queue is full" in str(exc):
                raise GuardianOwnerFenceError(
                    "owner assertion could not be admitted (queue full); ownership not disproven") from exc
            with self._lock:
                self._state = GuardianOwnerFenceState.FENCED
            raise GuardianOwnerFenceError("owner assertion failed; fence closed") from exc
        try:
            confirmed = future.result(timeout=timeout)
            if confirmed is not True or thread.state is not OwnerThreadState.READY:
                raise GuardianOwnerFenceError("owner thread did not confirm current ownership")
        except FutureTimeoutError as exc:
            with self._lock:
                self._state = GuardianOwnerFenceState.UNKNOWN
            raise GuardianOwnerFenceError("owner assertion timed out; ownership UNKNOWN") from exc
        except Exception as exc:
            with self._lock:
                self._state = GuardianOwnerFenceState.FENCED
            raise GuardianOwnerFenceError("owner assertion failed; fence closed") from exc

    def _release_lease(self, thread: GuardianOwnerThread, snapshot: _LeaseSnapshot,
                       timeout: float) -> None:
        with self._lock:
            if self._state is GuardianOwnerFenceState.STOPPED and self._lease_snapshot is None:
                return
            if (self._state is not GuardianOwnerFenceState.OWNED
                    or self._lease_snapshot != snapshot
                    or self._owner_thread is not thread):
                raise GuardianOwnerFenceError("stale or uncertain lease cannot be released")
            self._state = GuardianOwnerFenceState.RELEASING
        try:
            deadline = time.monotonic() + timeout
            submitter = (_create_owner_control_capability(thread) if self._dispatch_handlers else thread)
            submitter.submit("mark_release_intent").result(timeout=max(0.0, deadline - time.monotonic()))
            remaining = deadline - time.monotonic()
            if remaining < 0.05:  # minimum viable stop budget
                # G-07: never pass timeout=0 into thread.stop (ValueError
                # would mask the real cause); budget exhaustion is a fence
                # error with the lease retained.
                raise GuardianOwnerFenceError(
                    "release budget exhausted by mark_release_intent; owner thread stop not attempted, lease retained")
            thread.stop(timeout=remaining)
            if thread.state is not OwnerThreadState.STOPPED:
                raise GuardianOwnerFenceError("owner thread did not confirm STOPPED")
        except FutureTimeoutError as exc:
            with self._lock:
                self._state = GuardianOwnerFenceState.UNKNOWN
            raise GuardianOwnerFenceError("release intent timed out; owner remains retained") from exc
        except GuardianOwnerFenceError:
            with self._lock:
                self._state = GuardianOwnerFenceState.FENCED
            raise
        except Exception as exc:
            with self._lock:
                self._state = (GuardianOwnerFenceState.UNKNOWN
                               if thread.state in {OwnerThreadState.RELEASE_IN_PROGRESS,
                                                   OwnerThreadState.OWNERSHIP_UNKNOWN}
                               else GuardianOwnerFenceState.FENCED)
            raise GuardianOwnerFenceError("owner release not confirmed; lease retained") from exc
        with self._lock:
            self._state = GuardianOwnerFenceState.STOPPED
            self._lease_snapshot = None
            self._generation_result = None
            self._owner_thread = None


class _GuardianOwnerLease:
    __slots__ = ("_fence", "_thread", "_snapshot", "_command_timeout", "_shutdown_timeout")

    def __init__(self, fence: GuardianOwnerThreadFence, thread: GuardianOwnerThread,
                 snapshot: _LeaseSnapshot, command_timeout: float, shutdown_timeout: float) -> None:
        self._fence = fence
        self._thread = thread
        self._snapshot = snapshot
        self._command_timeout = command_timeout
        self._shutdown_timeout = shutdown_timeout

    @property
    def guardian_instance_id(self) -> str:
        return self._snapshot.guardian_instance_id

    @property
    def owner_generation(self) -> int:
        return self._snapshot.owner_generation

    @property
    def owner_instance_id(self) -> str:
        return self._snapshot.owner_instance_id

    def assert_current(self) -> None:
        self._fence._assert_lease_current(self._thread, self._snapshot, self._command_timeout)

    def release(self) -> None:
        self._fence._release_lease(self._thread, self._snapshot, self._shutdown_timeout)
