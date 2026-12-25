"""Offline Guardian owner-thread queue with fail-closed thread lifetime semantics.

This is an in-process composition primitive, not a security boundary against
hostile reflection/native code. Guard and handler references live in the worker
closure, not on the public facade. Production use remains disabled.
"""
from __future__ import annotations

import queue
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping


class OwnerThreadError(RuntimeError):
    pass


class OwnerThreadState(str, Enum):
    NEW = "NEW"
    STARTING = "STARTING"
    READY = "READY"
    DRAINING = "DRAINING"
    RELEASE_IN_PROGRESS = "RELEASE_IN_PROGRESS"
    STOPPED = "STOPPED"
    FENCED = "FENCED"
    OWNERSHIP_UNKNOWN = "OWNERSHIP_UNKNOWN"


@dataclass(frozen=True)
class _Command:
    name: str
    args: tuple[Any, ...]
    future: Future[Any]
    dispatch: tuple[str, int, str] | None = None


class _DispatcherSubmitCapability:
    __slots__ = ("_submit",)

    def __init__(self, submit):
        self._submit = submit

    def submit(self, request_id: str, owner_generation: int, binding_digest: str,
               name: str, *args: Any) -> Future[Any]:
        return self._submit(request_id, owner_generation, binding_digest, name, tuple(args))


class _OwnerControlCapability:
    """Narrow lifecycle-only channel for the trusted OwnerFence adapter."""

    __slots__ = ("_submit",)

    def __init__(self, submit):
        self._submit = submit

    def submit(self, name: str, *args: Any) -> Future[Any]:
        return self._submit(name, tuple(args))


class GuardianOwnerThread:
    """Public data-only command facade; sensitive worker objects stay in closures.

    Drain semantics (G-06): the in-flight handler runs to completion; queued
    commands that have not started are rejected (their futures complete with
    OwnerThreadError and any dispatch intent remains PREPARED for ledger
    reconciliation, since claim/start CAS only run when a command starts).
    If the in-flight handler never returns, drain times out, the thread is
    FENCED and parked, queued futures are rejected, and the in-flight future
    remains pending until the handler returns; process exit is the boundary.
    Concurrent stop() calls join the same shutdown instead of erroring.

    On any post-start uncertainty the owner thread parks instead of returning.
    This keeps the Windows thread identity alive so a held mutex is not silently
    abandoned merely because the Python worker function returned. Process exit is
    the crash boundary; Windows will then expose WAIT_ABANDONED to the next owner.
    """

    __slots__ = ("_submit_impl", "_dispatch_submit_impl", "_stop_impl", "_state_impl", "_owner_ident_impl",
                 "_start_impl", "_thread", "_startup_timeout", "_shutdown_timeout", "_dispatch_only",
                 "_control_submit_impl", "_control_commands")

    def __setattr__(self, name: str, value: object) -> None:
        if hasattr(self, name):
            raise AttributeError(f"OwnerThread field {name!r} is immutable after initialization")
        object.__setattr__(self, name, value)

    def __init__(self, *, acquire_guard: Callable[[], Any],
                 handlers: Mapping[str, Callable[..., Any]],
                 queue_capacity: int = 64,
                 startup_timeout: float = 5.0,
                 shutdown_timeout: float = 5.0,
                 poll_interval: float = 0.01,
                 claim_dispatch_intent: Callable[[str, int, str], bool] | None = None,
                 start_dispatch_intent: Callable[[str, int, str], bool] | None = None,
                 complete_dispatch_intent: Callable[[str, int, str], bool] | None = None,
                 dispatch_only: bool = False,
                 control_commands: frozenset[str] = frozenset()) -> None:
        if not callable(acquire_guard):
            raise TypeError("acquire_guard must be callable")
        if type(dispatch_only) is not bool:
            raise TypeError("dispatch_only must be bool")
        dispatch_callbacks = (claim_dispatch_intent, start_dispatch_intent, complete_dispatch_intent)
        if dispatch_only and not all(callable(value) for value in dispatch_callbacks):
            raise TypeError("dispatch_only requires all dispatch intent callbacks")
        if any(value is not None for value in dispatch_callbacks) and not all(callable(value) for value in dispatch_callbacks):
            raise TypeError("all three dispatch intent callbacks must be supplied together")
        if not isinstance(handlers, Mapping) or not handlers or any(
            not isinstance(k, str) or not k or not callable(v) for k, v in handlers.items()
        ):
            raise TypeError("handlers must be a non-empty name-to-callable mapping")
        if not isinstance(control_commands, frozenset) or any(
            not isinstance(name, str) or not name or name not in handlers for name in control_commands
        ):
            raise TypeError("control_commands must be a frozenset of allowlisted handler names")
        if control_commands and not dispatch_only:
            raise ValueError("lifecycle control capability is reserved for dispatch_only owner threads")
        if type(queue_capacity) is not int or not 1 <= queue_capacity <= 4096:
            raise ValueError("queue_capacity must be 1..4096")
        for name, value in (("startup_timeout", startup_timeout),
                            ("shutdown_timeout", shutdown_timeout),
                            ("poll_interval", poll_interval)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                raise ValueError(f"{name} must be positive")

        command_queue: queue.Queue[_Command] = queue.Queue(maxsize=queue_capacity)
        lock = threading.RLock()
        state = {"value": OwnerThreadState.NEW}
        startup_event = threading.Event()
        startup_error: list[BaseException | None] = [None]
        drained_event = threading.Event()
        release_decision = threading.Event()
        release_authorized = {"value": False}
        release_cancelled = {"value": False}
        finished_event = threading.Event()
        park_event = threading.Event()
        owner_ident: list[int | None] = [None]
        thread_ref: list[threading.Thread | None] = [None]
        handler_map = dict(handlers)
        startup_timeout_value = float(startup_timeout)
        shutdown_timeout_value = float(shutdown_timeout)
        poll_interval_value = float(poll_interval)

        def set_state(new_state: OwnerThreadState) -> None:
            with lock:
                state["value"] = new_state

        def reject_pending(reason: str) -> None:
            while True:
                try:
                    command = command_queue.get_nowait()
                except queue.Empty:
                    return
                if not command.future.done():
                    command.future.set_exception(OwnerThreadError(reason))
                command_queue.task_done()

        def park_forever() -> None:
            # Deliberately no normal wake-up: an acquired OS mutex is thread-owned.
            # The only supported recovery after an uncertain owner is process exit.
            park_event.wait()

        def worker() -> None:
            guard: Any = None
            acquired_or_unknown = True
            owner_ident[0] = threading.get_ident()
            try:
                guard = acquire_guard()
                if getattr(guard, "was_abandoned", False):
                    reconcile = getattr(guard, "reconcile_with_observer", None)
                    if not callable(reconcile):
                        raise OwnerThreadError("abandoned mutex lacks trusted reconciliation")
                    reconcile()
                guard.assert_owned_by_current_thread()
                with lock:
                    if state["value"] is not OwnerThreadState.STARTING:
                        raise OwnerThreadError("startup was cancelled or fenced")
                    state["value"] = OwnerThreadState.READY
                startup_event.set()
            except BaseException as exc:
                startup_error[0] = exc
                set_state(OwnerThreadState.FENCED)
                startup_event.set()
                reject_pending("owner startup failed; command rejected")
                # acquire_guard may have acquired a native mutex before raising;
                # retaining this OS thread is the conservative fail-closed choice.
                if acquired_or_unknown:
                    park_forever()
                    return

            while True:
                try:
                    command = command_queue.get(timeout=poll_interval_value)
                except queue.Empty:
                    with lock:
                        current = state["value"]
                        empty = command_queue.empty()
                    if current in {OwnerThreadState.FENCED, OwnerThreadState.OWNERSHIP_UNKNOWN}:
                        reject_pending("owner thread is fenced; no further command may run")
                        park_forever()
                        return
                    if current is OwnerThreadState.DRAINING and empty:
                        drained_event.set()
                        release_decision.wait()
                        with lock:
                            cancelled = (release_cancelled["value"] or state["value"] not in
                                         {OwnerThreadState.DRAINING, OwnerThreadState.RELEASE_IN_PROGRESS})
                            authorized = (release_authorized["value"] and not cancelled
                                          and state["value"] is OwnerThreadState.RELEASE_IN_PROGRESS)
                        if not authorized:
                            set_state(OwnerThreadState.FENCED)
                            park_forever()
                            return
                        try:
                            # Once this call starts it cannot be cancelled safely.
                            # Caller timeout reports IN_PROGRESS/UNKNOWN, not cancel.
                            guard.assert_owned_by_current_thread()
                            guard.release()
                        except BaseException:
                            set_state(OwnerThreadState.OWNERSHIP_UNKNOWN)
                            finished_event.set()
                            park_forever()
                            return
                        set_state(OwnerThreadState.STOPPED)
                        finished_event.set()
                        return
                    continue

                try:
                    with lock:
                        current = state["value"]
                    if current is not OwnerThreadState.READY:
                        if not command.future.done():
                            command.future.set_exception(OwnerThreadError("owner thread is not READY"))
                        reject_pending("owner thread is not READY")
                        if current in {OwnerThreadState.FENCED, OwnerThreadState.OWNERSHIP_UNKNOWN}:
                            finished_event.set()
                            park_forever()
                            return
                        continue
                    if not command.future.set_running_or_notify_cancel():
                        continue
                    guard.assert_owned_by_current_thread()
                    if command.dispatch is not None:
                        if not all(callable(value) for value in dispatch_callbacks):
                            raise OwnerThreadError("dispatch capability is not configured")
                        request_id, generation, binding_digest = command.dispatch
                        if claim_dispatch_intent(request_id, generation, binding_digest) is not True:
                            raise OwnerThreadError("dispatch intent PREPARED->CLAIMED CAS failed; owner queue fenced")
                        if start_dispatch_intent(request_id, generation, binding_digest) is not True:
                            raise OwnerThreadError("dispatch intent CLAIMED->RUNNING CAS failed; owner queue fenced")
                    result = handler_map[command.name](*command.args)
                    guard.assert_owned_by_current_thread()
                    if command.dispatch is not None:
                        request_id, generation, binding_digest = command.dispatch
                        if complete_dispatch_intent(request_id, generation, binding_digest) is not True:
                            raise OwnerThreadError("dispatch intent RUNNING->COMPLETED CAS failed; owner queue fenced")
                    command.future.set_result(result)
                except BaseException as exc:
                    # Publish the fence before completing the Future: callbacks
                    # must never observe a failed owner command while state still
                    # appears READY and accidentally leave the IPC host accepting.
                    set_state(OwnerThreadState.FENCED)
                    if not command.future.done():
                        command.future.set_exception(exc)
                    reject_pending("an earlier owner command failed; queue permanently fenced")
                    finished_event.set()
                    park_forever()
                    return
                finally:
                    command_queue.task_done()

        thread = threading.Thread(target=worker, name="xg-guardian-owner", daemon=True)
        thread_ref[0] = thread

        def submit_impl(name: str, args: tuple[Any, ...]) -> Future[Any]:
            if dispatch_only:
                raise OwnerThreadError("ordinary submit is disabled; use the Dispatcher capability")
            if not isinstance(name, str) or name not in handler_map:
                raise OwnerThreadError("command is not in the owner-thread allowlist")
            future: Future[Any] = Future()
            with lock:
                if state["value"] is not OwnerThreadState.READY:
                    raise OwnerThreadError("owner thread is not accepting commands")
                try:
                    command_queue.put_nowait(_Command(name, args, future))
                except queue.Full as exc:
                    raise OwnerThreadError("owner command queue is full") from exc
            return future

        def dispatch_submit_impl(request_id: str, owner_generation: int, binding_digest: str,
                                 name: str, args: tuple[Any, ...]) -> Future[Any]:
            if not all(callable(value) for value in dispatch_callbacks):
                raise OwnerThreadError("dispatch capability is not configured")
            if not isinstance(request_id, str) or len(request_id) != 32 or any(c not in "0123456789abcdef" for c in request_id):
                raise OwnerThreadError("invalid dispatch request_id")
            if type(owner_generation) is not int or owner_generation <= 0:
                raise OwnerThreadError("invalid dispatch owner_generation")
            if not isinstance(binding_digest, str) or len(binding_digest) != 64 or any(c not in "0123456789abcdef" for c in binding_digest):
                raise OwnerThreadError("invalid dispatch binding digest")
            if not isinstance(name, str) or name not in handler_map:
                raise OwnerThreadError("dispatch handler is not in the owner-thread allowlist")
            future: Future[Any] = Future()
            with lock:
                if state["value"] is not OwnerThreadState.READY:
                    raise OwnerThreadError("owner thread is not accepting dispatch commands")
                try:
                    command_queue.put_nowait(_Command(name, args, future, (request_id, owner_generation, binding_digest)))
                except queue.Full as exc:
                    raise OwnerThreadError("owner command queue is full") from exc
            return future

        def control_submit_impl(name: str, args: tuple[Any, ...]) -> Future[Any]:
            if name not in control_commands or name not in handler_map:
                raise OwnerThreadError("command is not in the OwnerFence lifecycle control allowlist")
            future: Future[Any] = Future()
            with lock:
                if state["value"] is not OwnerThreadState.READY:
                    raise OwnerThreadError("owner thread is not accepting lifecycle control commands")
                try:
                    command_queue.put_nowait(_Command(name, args, future))
                except queue.Full as exc:
                    raise OwnerThreadError("owner lifecycle control queue is full") from exc
            return future

        def state_impl() -> OwnerThreadState:
            with lock:
                return state["value"]

        def owner_ident_impl() -> int | None:
            return owner_ident[0]

        def start_impl() -> None:
            with lock:
                if state["value"] is not OwnerThreadState.NEW:
                    raise OwnerThreadError("owner thread can only be started once")
                state["value"] = OwnerThreadState.STARTING
            try:
                thread.start()
            except BaseException as exc:
                startup_error[0] = exc
                set_state(OwnerThreadState.FENCED)
                startup_event.set()
                finished_event.set()
                raise OwnerThreadError("owner thread could not start") from exc
            if not startup_event.wait(startup_timeout_value):
                set_state(OwnerThreadState.FENCED)
                reject_pending("owner startup timed out; command rejected")
                raise OwnerThreadError("owner startup not confirmed; worker remains fenced")
            if startup_error[0] is not None:
                raise OwnerThreadError("owner acquisition/reconciliation failed; worker remains parked") from startup_error[0]
            if state_impl() is not OwnerThreadState.READY:
                raise OwnerThreadError("owner thread did not reach READY")

        def stop_impl(timeout: float | None) -> None:
            wait_for = shutdown_timeout_value if timeout is None else timeout
            if isinstance(wait_for, bool) or not isinstance(wait_for, (int, float)) or wait_for <= 0:
                raise ValueError("timeout must be positive")
            current_thread = thread_ref[0]
            if current_thread is threading.current_thread():
                raise OwnerThreadError("owner thread cannot synchronously stop itself")
            deadline = time.monotonic() + float(wait_for)
            with lock:
                current = state["value"]
                if current is OwnerThreadState.STOPPED:
                    return
                if current in {OwnerThreadState.DRAINING,
                               OwnerThreadState.RELEASE_IN_PROGRESS}:
                    join_existing = True
                elif current is not OwnerThreadState.READY:
                    raise OwnerThreadError(f"owner thread cannot stop from {current.value}")
                else:
                    join_existing = False
                    state["value"] = OwnerThreadState.DRAINING
            if join_existing:
                # G-06: a concurrent stop joins the in-flight shutdown and
                # observes the same outcome instead of a bare error.
                remaining = max(0.0, deadline - time.monotonic())
                if not finished_event.wait(remaining):
                    raise OwnerThreadError(
                        "owner shutdown already in progress; outcome not confirmed within timeout")
                final_state = state_impl()
                if final_state is OwnerThreadState.STOPPED:
                    return
                raise OwnerThreadError(
                    f"owner shutdown finished without STOPPED confirmation (state={final_state.value})")
            remaining = max(0.0, deadline - time.monotonic())
            if not drained_event.wait(remaining):
                with lock:
                    if state["value"] is OwnerThreadState.DRAINING:
                        state["value"] = OwnerThreadState.FENCED
                    release_cancelled["value"] = True
                # Queued (never-started) commands get a terminal future even
                # though the in-flight handler is stuck (G-06).
                reject_pending("owner drain timed out; queued command rejected before start")
                release_decision.set()
                finished_event.set()
                raise OwnerThreadError("drain not confirmed; owner thread remains alive and fenced; release not authorized")
            with lock:
                if state["value"] is not OwnerThreadState.DRAINING:
                    release_cancelled["value"] = True
                    release_decision.set()
                    raise OwnerThreadError("owner became fenced before release authorization")
                release_authorized["value"] = True
                # Commit point: after this transition release is authorized and
                # cannot be cancelled by a caller timeout, even before the worker
                # wakes and enters the native ReleaseMutex call.
                state["value"] = OwnerThreadState.RELEASE_IN_PROGRESS
            release_decision.set()
            remaining = max(0.0, deadline - time.monotonic())
            if not finished_event.wait(remaining):
                with lock:
                    current = state["value"]
                if current is OwnerThreadState.RELEASE_IN_PROGRESS:
                    raise OwnerThreadError("release/close is IN_PROGRESS; outcome UNKNOWN until owner thread confirms completion; it was not cancelled")
                raise OwnerThreadError("owner shutdown not confirmed; inspect state before retrying")
            final_state = state_impl()
            if final_state is OwnerThreadState.OWNERSHIP_UNKNOWN:
                raise OwnerThreadError("release outcome UNKNOWN; owner thread remains parked and no further operations are allowed")
            if final_state is not OwnerThreadState.STOPPED:
                raise OwnerThreadError("owner did not confirm STOPPED")

        object.__setattr__(self, "_submit_impl", submit_impl)
        object.__setattr__(self, "_dispatch_submit_impl", dispatch_submit_impl)
        object.__setattr__(self, "_stop_impl", stop_impl)
        object.__setattr__(self, "_state_impl", state_impl)
        object.__setattr__(self, "_owner_ident_impl", owner_ident_impl)
        object.__setattr__(self, "_thread", None)
        object.__setattr__(self, "_thread", thread)
        object.__setattr__(self, "_startup_timeout", startup_timeout_value)
        object.__setattr__(self, "_shutdown_timeout", shutdown_timeout_value)
        object.__setattr__(self, "_dispatch_only", dispatch_only)
        object.__setattr__(self, "_control_submit_impl", control_submit_impl)
        object.__setattr__(self, "_control_commands", control_commands)
        object.__setattr__(self, "_start_impl", start_impl)

    def start(self) -> None:
        self._start_impl()

    def submit(self, name: str, *args: Any) -> Future[Any]:
        return self._submit_impl(name, tuple(args))

    def stop(self, *, timeout: float | None = None) -> None:
        self._stop_impl(timeout)

    @property
    def state(self) -> OwnerThreadState:
        return self._state_impl()

    @property
    def owner_thread_ident(self) -> int | None:
        return self._owner_ident_impl()

    @property
    def worker_alive(self) -> bool:
        thread = self._thread
        return bool(thread and thread.is_alive())

    @property
    def dispatch_only(self) -> bool:
        return self._dispatch_only


def _create_owner_control_capability(owner_thread: GuardianOwnerThread) -> _OwnerControlCapability:
    """Internal lifecycle hook; only allowlisted control commands can be queued."""
    if not isinstance(owner_thread, GuardianOwnerThread):
        raise TypeError("GuardianOwnerThread required")
    if not owner_thread.dispatch_only or not owner_thread._control_commands:
        raise OwnerThreadError("OwnerFence control capability requires a dispatch_only thread with control allowlist")
    return _OwnerControlCapability(owner_thread._control_submit_impl)


def _create_dispatcher_submit_capability(owner_thread: GuardianOwnerThread) -> _DispatcherSubmitCapability:
    """Internal composition hook; ordinary callers only receive submit(name, *args)."""
    if not isinstance(owner_thread, GuardianOwnerThread):
        raise TypeError("GuardianOwnerThread required")
    if not owner_thread.dispatch_only:
        raise OwnerThreadError("dispatcher capability requires dispatch_only Owner Thread")
    return _DispatcherSubmitCapability(owner_thread._dispatch_submit_impl)
