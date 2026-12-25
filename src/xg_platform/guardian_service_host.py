"""Offline Guardian Service Host composition and lifecycle gate.

This module composes injected owner-fence, recovery-supervisor and IPC-listener
contracts. It contains no SCM registration, concrete IPC transport or Win32
resource operations. Production readiness requires separately reviewed,
durable cross-process implementations of the injected contracts.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from .guardian_runtime import GuardianRecoveryReport, GuardianRecoverySupervisor, GuardianRuntimeState


class GuardianServiceHostError(RuntimeError):
    """The Guardian host cannot safely advance its lifecycle."""


class GuardianServiceHostState(str, Enum):
    STOPPED = "STOPPED"
    ACQUIRING_OWNER = "ACQUIRING_OWNER"
    RECOVERING = "RECOVERING"
    RECOVERY_ONLY = "RECOVERY_ONLY"
    READY = "READY"
    STOPPING = "STOPPING"
    FENCED = "FENCED"
    FAILED = "FAILED"


_INSTANCE_ID_RE = re.compile(r"^[0-9a-f]{32}$")


class GuardianOwnerLease(Protocol):
    """Lease backed by a durable cross-process exclusive owner fence."""

    @property
    def guardian_instance_id(self) -> str: ...

    @property
    def owner_generation(self) -> int: ...

    @property
    def owner_instance_id(self) -> str: ...

    def assert_current(self) -> None:
        """Raise unless this process still owns the durable fence and epoch."""
        ...

    def release(self) -> None:
        """Release only this exact lease; implementations must reject stale owners."""
        ...


class GuardianOwnerFence(Protocol):
    def acquire(self) -> GuardianOwnerLease:
        """Acquire the cross-process exclusive fence or fail closed."""
        ...


class GuardianAdditionalReadinessGate(Protocol):
    """Additional durable gate that must be READY before IPC can start."""

    def start(self, lease: GuardianOwnerLease) -> bool: ...
    def retry(self, lease: GuardianOwnerLease) -> bool: ...
    def stop_accepting(self) -> None: ...
    def owner_fence_lost(self) -> None: ...


class GuardianListenerState(str, Enum):
    STOPPED = "STOPPED"
    STARTING = "STARTING"
    ACCEPTING = "ACCEPTING"
    STOPPING = "STOPPING"
    FAILED = "FAILED"


class GuardianIpcListener(Protocol):
    """Production listener contract (G-01).

    stop() MUST be bounded by timeout_seconds: stop accepting first, then
    fence/drain in-flight connections within the budget, and raise unless
    STOPPED is confirmed. It must never block unboundedly. state/accepting/
    in_flight_connections make the physical accept surface observable; the
    host validates them at composition time and surfaces them in every
    report (P0-F). A listener that fails asynchronously after start MUST
    reflect that in state/accepting and notify the composition owner (which
    fences the host); silent death with accepting=True is a contract breach.
    """

    @property
    def state(self) -> GuardianListenerState: ...

    @property
    def accepting(self) -> bool: ...

    @property
    def in_flight_connections(self) -> int: ...

    def start(self, guardian_instance_id: str, owner_generation: int) -> None:
        """Start accepting bounded IPC only for the supplied current epoch."""
        ...

    def stop(self, timeout_seconds: float = 5.0) -> None:
        """Idempotently stop and drain within timeout_seconds; raise unless STOPPED is confirmed."""
        ...


@dataclass(frozen=True)
class GuardianServiceHostReport:
    state: GuardianServiceHostState
    guardian_instance_id: str | None
    owner_generation: int | None
    listener_started: bool
    recovery: GuardianRecoveryReport | None
    # G-05: per-step outcome of the most recent owner_fence_lost(), so a
    # caller can distinguish "fenced and confirmed stopped" from "fenced
    # but the listener stop is unconfirmed". None means that step has not
    # been attempted (or was not applicable, e.g. listener never started).
    fence_listener_stop_confirmed: bool | None = None
    fence_gate_confirmed: bool | None = None
    fence_supervisor_confirmed: bool | None = None
    fence_errors: tuple[str, ...] = ()
    # P0-F: physical accept-surface observability, read defensively from the
    # listener on every report. None means unobservable (property raised or
    # returned an invalid type) and is treated fail-closed below.
    listener_state: GuardianListenerState | None = None
    listener_accepting: bool | None = None
    listener_in_flight_connections: int | None = None
    # Audit record under which a fenced lease reference was reconciled
    # (dropped without release; a stale lease is never released).
    lease_reconciled_audit_record_id: str | None = None

    @property
    def accepting_requests(self) -> bool:
        # A READY host whose listener no longer accepts (or whose accept
        # surface is unobservable) must not claim to accept requests.
        return (self.state is GuardianServiceHostState.READY
                and self.listener_started
                and self.listener_accepting is True)

    @property
    def fence_fully_confirmed(self) -> bool:
        """True only when every attempted fence step confirmed."""
        steps = (self.fence_listener_stop_confirmed, self.fence_gate_confirmed,
                 self.fence_supervisor_confirmed)
        return any(step is not None for step in steps) and all(
            step is not False for step in steps)


def _read_listener_surface(listener) -> tuple[GuardianListenerState | None, bool | None, int | None]:
    """Defensively read the listener accept surface (G-11 style).

    Any property that raises or returns an invalid type reads as None
    (unobservable), never as a healthy value.
    """
    try:
        state = listener.state
    except Exception:
        state = None
    if not isinstance(state, GuardianListenerState):
        state = None
    try:
        accepting = listener.accepting
    except Exception:
        accepting = None
    if type(accepting) is not bool:
        accepting = None
    try:
        in_flight = listener.in_flight_connections
    except Exception:
        in_flight = None
    if type(in_flight) is not int or in_flight < 0:
        in_flight = None
    return state, accepting, in_flight


class GuardianServiceHost:
    """Enforce owner-fence -> recovery -> READY -> IPC listener startup ordering."""

    def __init__(
        self,
        *,
        owner_fence: GuardianOwnerFence,
        supervisor: GuardianRecoverySupervisor,
        listener: GuardianIpcListener,
        readiness_gate: GuardianAdditionalReadinessGate | None = None,
        listener_stop_timeout_seconds: float = 5.0,
    ) -> None:
        if not (0 < listener_stop_timeout_seconds <= 60):
            raise ValueError("listener_stop_timeout_seconds must be in (0, 60]")
        for name, obj, methods in (
            ("owner_fence", owner_fence, ("acquire",)),
            ("supervisor", supervisor, ("start", "retry_reconciliation", "stop_accepting",
                                        "latch_quarantine_failure", "clear_quarantine_fence_after_audit")),
            ("listener", listener, ("start", "stop")),
        ):
            if any(not callable(getattr(obj, method, None)) for method in methods):
                raise TypeError(f"{name} does not implement the required lifecycle contract")
        if readiness_gate is not None and any(
            not callable(getattr(readiness_gate, method, None))
            for method in ("start", "retry", "stop_accepting", "owner_fence_lost")
        ):
            raise TypeError("readiness_gate does not implement the additional lifecycle contract")
        # P0-F: the G-01 observability surface is part of the composition
        # contract, not optional. A listener without state/accepting/
        # in_flight_connections cannot be composed, because the host could
        # neither verify the accept surface nor report it truthfully.
        listener_state, listener_accepting, listener_in_flight = _read_listener_surface(listener)
        if listener_state is None or listener_accepting is None or listener_in_flight is None:
            raise TypeError(
                "listener does not implement the G-01 observability contract "
                "(state: GuardianListenerState, accepting: bool, "
                "in_flight_connections: int >= 0)")
        self._owner_fence = owner_fence
        self._supervisor = supervisor
        self._listener = listener
        self._readiness_gate = readiness_gate
        self._state = GuardianServiceHostState.STOPPED
        self._lease: GuardianOwnerLease | None = None
        self._listener_started = False
        self._last_recovery: GuardianRecoveryReport | None = None
        self._state_lock = threading.RLock()
        # Serializes start/retry/stop. A durable owner fence, not this lock,
        # remains the cross-process exclusivity mechanism.
        self._lifecycle_lock = threading.RLock()
        self._listener_stop_timeout = float(listener_stop_timeout_seconds)
        self._listener_stop_thread: threading.Thread | None = None
        self._listener_stop_error: BaseException | None = None
        # G-05: last owner_fence_lost() per-step outcome, surfaced in report().
        self._fence_listener_stop_confirmed: bool | None = None
        self._fence_gate_confirmed: bool | None = None
        self._fence_supervisor_confirmed: bool | None = None
        self._fence_errors: tuple[str, ...] = ()
        self._lease_reconciled_audit_record_id: str | None = None

    @property
    def state(self) -> GuardianServiceHostState:
        with self._state_lock:
            return self._state

    @property
    def accepting_requests(self) -> bool:
        return self.report().accepting_requests

    def report(self) -> GuardianServiceHostReport:
        with self._state_lock:
            # G-11: a lease whose attributes raise must not break report().
            try:
                instance_id = getattr(self._lease, "guardian_instance_id", None) if self._lease is not None else None
            except Exception:
                instance_id = None
            try:
                generation = getattr(self._lease, "owner_generation", None) if self._lease is not None else None
            except Exception:
                generation = None
            listener_state, listener_accepting, listener_in_flight = _read_listener_surface(self._listener)
            return GuardianServiceHostReport(
                self._state, instance_id, generation, self._listener_started,
                self._last_recovery,
                fence_listener_stop_confirmed=self._fence_listener_stop_confirmed,
                fence_gate_confirmed=self._fence_gate_confirmed,
                fence_supervisor_confirmed=self._fence_supervisor_confirmed,
                fence_errors=self._fence_errors,
                listener_state=listener_state,
                listener_accepting=listener_accepting,
                listener_in_flight_connections=listener_in_flight,
                lease_reconciled_audit_record_id=self._lease_reconciled_audit_record_id)

    @staticmethod
    def _validate_lease(lease: GuardianOwnerLease) -> None:
        if lease is None:
            raise GuardianServiceHostError("owner fence returned no lease")
        instance_id = getattr(lease, "guardian_instance_id", None)
        generation = getattr(lease, "owner_generation", None)
        owner_id = getattr(lease, "owner_instance_id", None)
        if not isinstance(instance_id, str) or not _INSTANCE_ID_RE.fullmatch(instance_id):
            raise GuardianServiceHostError("owner lease guardian_instance_id is invalid")
        if type(generation) is not int or generation < 1:
            raise GuardianServiceHostError("owner lease owner_generation is invalid")
        if not isinstance(owner_id, str) or not _INSTANCE_ID_RE.fullmatch(owner_id):
            raise GuardianServiceHostError("owner lease owner_instance_id is invalid")
        if not callable(getattr(lease, "assert_current", None)) or not callable(getattr(lease, "release", None)):
            raise GuardianServiceHostError("owner lease lacks fencing operations")

    def start(self) -> GuardianServiceHostReport:
        with self._lifecycle_lock:
            preexisting_fence = False
            with self._state_lock:
                if self._state is GuardianServiceHostState.READY:
                    return self.report()
                if self._state is GuardianServiceHostState.FENCED or getattr(self._supervisor, "quarantine_fenced", False):
                    self._state = GuardianServiceHostState.FENCED
                    preexisting_fence = True
                elif self._state is GuardianServiceHostState.RECOVERY_ONLY:
                    raise GuardianServiceHostError(
                        "Guardian host is RECOVERY_ONLY; use retry_recovery() "
                        "instead of start()")
                elif self._state is not GuardianServiceHostState.STOPPED:
                    raise GuardianServiceHostError("Guardian host cannot start from its current state")
                else:
                    self._state = GuardianServiceHostState.ACQUIRING_OWNER
            if preexisting_fence:
                # Synchronize every readiness participant even when a durable
                # Guardian quarantine blocks startup before Owner Lease acquisition.
                if self._readiness_gate is not None:
                    try:
                        self._readiness_gate.owner_fence_lost()
                    except Exception:
                        pass
                raise GuardianServiceHostError("Guardian is persistently FENCED; explicit recovery and audit are required")
            try:
                lease = self._owner_fence.acquire()
                # Retain the returned lease before validating it: never silently
                # discard an uncertain ownership token returned by the provider.
                with self._state_lock:
                    self._lease = lease
                self._validate_lease(lease)
                lease.assert_current()
                gate_ready = True
                if self._readiness_gate is not None:
                    gate_ready = self._readiness_gate.start(lease)
                    if type(gate_ready) is not bool:
                        raise GuardianServiceHostError("additional readiness gate must return bool")
                with self._state_lock:
                    self._state = GuardianServiceHostState.RECOVERING
                recovery = self._supervisor.start()
                with self._state_lock:
                    self._last_recovery = recovery
                    self._state = (GuardianServiceHostState.RECOVERY_ONLY
                                   if not recovery.accepting_requests or not gate_ready
                                   else GuardianServiceHostState.RECOVERING)
                if recovery.accepting_requests and gate_ready:
                    self._activate_listener()
                return self.report()
            except BaseException as exc:
                # G-11: KeyboardInterrupt/SystemExit also get compensation
                # (gate revocation) before propagating unwrapped.
                if getattr(exc, "quarantine_persistence_failed", False):
                    # Persist the Guardian-wide latch in its independent ledger.
                    # The Supervisor sets its in-memory state to FENCED before I/O.
                    try:
                        self._supervisor.latch_quarantine_failure(str(exc))
                    except Exception:
                        # Even if the independent journal is unavailable, this
                        # host instance remains FENCED and cannot restart in-place.
                        pass
                with self._state_lock:
                    if (self._state is GuardianServiceHostState.FENCED
                            or getattr(exc, "quarantine_persistence_failed", False)
                            or getattr(self._supervisor, "quarantine_fenced", False)):
                        self._state = GuardianServiceHostState.FENCED
                    else:
                        self._state = GuardianServiceHostState.FAILED
                    failed_state = self._state
                # The dispatch gate may already have published READY before the
                # resource supervisor fails. Revoke that readiness before the
                # startup exception escapes; never leave a READY Dispatcher behind.
                if self._readiness_gate is not None:
                    try:
                        if failed_state is GuardianServiceHostState.FENCED:
                            self._readiness_gate.owner_fence_lost()
                        else:
                            self._readiness_gate.stop_accepting()
                    except Exception:
                        # Host remains FAILED/FENCED; a gate revocation failure
                        # must not turn a failed startup into an accepting state.
                        pass
                if not isinstance(exc, Exception):
                    raise
                if isinstance(exc, GuardianServiceHostError):
                    raise
                raise GuardianServiceHostError("Guardian host startup failed closed") from exc

    def clear_quarantine_fence_after_audit(self, *, audit_record_id: str) -> GuardianServiceHostReport:
        """Explicit operator recovery; a durable audit record is mandatory."""
        with self._lifecycle_lock:
            with self._state_lock:
                if self._state is not GuardianServiceHostState.FENCED or self._listener_started:
                    raise GuardianServiceHostError("only a stopped, listener-inactive FENCED host can be recovered")
                if self._lease is not None:
                    raise GuardianServiceHostError("owner lease must be explicitly reconciled before quarantine recovery")
            self._supervisor.clear_quarantine_fence_after_audit(audit_record_id)
            with self._state_lock:
                self._state = GuardianServiceHostState.STOPPED
                self._last_recovery = None
            return self.report()

    def reconcile_fenced_lease_after_audit(self, *, audit_record_id: str) -> GuardianServiceHostReport:
        """Explicit operator reconciliation of a retained fenced lease (P0-F).

        A FENCED host retains its (stale) lease reference forever: stop()
        refuses FENCED, owner_fence_lost() never releases a stale lease, and
        clear_quarantine_fence_after_audit() requires the lease to already be
        reconciled — without this entry point that state was unreachable
        in-process. Reconciliation drops the reference WITHOUT calling
        release() (a stale lease must never be released; the durable fence
        provider owns expiry/takeover), and only once every fence step is
        confirmed: listener stop confirmed (or never started), gate and
        supervisor fence confirmed. The audit record id is retained in the
        report. This does not clear the fence itself; that remains
        clear_quarantine_fence_after_audit()'s separate audited step.
        """
        if not isinstance(audit_record_id, str) or not audit_record_id.strip():
            raise GuardianServiceHostError("a durable audit record id is required to reconcile a fenced lease")
        with self._lifecycle_lock:
            with self._state_lock:
                if self._state is not GuardianServiceHostState.FENCED:
                    raise GuardianServiceHostError("only a FENCED host can reconcile a fenced lease")
                if self._lease is None:
                    raise GuardianServiceHostError("no retained lease to reconcile")
                if self._listener_started or self._fence_listener_stop_confirmed is False:
                    raise GuardianServiceHostError(
                        "listener stop is unconfirmed; retry owner_fence_lost() before reconciling the lease")
                if self._fence_gate_confirmed is False or self._fence_supervisor_confirmed is False:
                    raise GuardianServiceHostError(
                        "gate/supervisor fence is unconfirmed; retry owner_fence_lost() before reconciling the lease")
                # Never release(): the lease is stale by definition here.
                self._lease = None
                self._lease_reconciled_audit_record_id = audit_record_id
            return self.report()

    def retry_recovery(self) -> GuardianServiceHostReport:
        with self._lifecycle_lock:
            with self._state_lock:
                if self._state is not GuardianServiceHostState.RECOVERY_ONLY or self._lease is None:
                    raise GuardianServiceHostError("recovery retry is allowed only while owner-held RECOVERY_ONLY")
                lease = self._lease
            try:
                lease.assert_current()
                gate_ready = True
                if self._readiness_gate is not None:
                    gate_ready = self._readiness_gate.retry(lease)
                    if type(gate_ready) is not bool:
                        raise GuardianServiceHostError("additional readiness retry gate must return bool")
                if getattr(self._supervisor, "state", None) is GuardianRuntimeState.READY:
                    # The resource ledger may already be READY while the additional
                    # authorization gate remains RECOVERY_ONLY; do not retry a READY supervisor.
                    recovery = GuardianRecoveryReport(0, 0, 0, 0, GuardianRuntimeState.READY)
                else:
                    recovery = self._supervisor.retry_reconciliation()
                with self._state_lock:
                    self._last_recovery = recovery
                    if not recovery.accepting_requests or not gate_ready:
                        self._state = GuardianServiceHostState.RECOVERY_ONLY
                if recovery.accepting_requests and gate_ready:
                    self._activate_listener()
                return self.report()
            except BaseException as exc:
                with self._state_lock:
                    if self._state is not GuardianServiceHostState.FENCED:
                        self._state = GuardianServiceHostState.FAILED
                    failed_state = self._state
                if self._readiness_gate is not None:
                    try:
                        if failed_state is GuardianServiceHostState.FENCED:
                            self._readiness_gate.owner_fence_lost()
                        else:
                            self._readiness_gate.stop_accepting()
                    except Exception:
                        pass
                if not isinstance(exc, Exception):
                    raise
                if isinstance(exc, GuardianServiceHostError):
                    raise
                raise GuardianServiceHostError("Guardian recovery retry failed closed") from exc


    def _stop_listener_bounded(self, timeout_seconds: float | None = None) -> None:
        """Call listener.stop with a hard timeout escape (G-01).

        Even a listener that ignores its timeout budget cannot block the
        lifecycle lock unboundedly: the call runs on a daemon thread and we
        raise once the budget expires, retaining _listener_started so the
        unconfirmed state stays observable and retryable. A retry joins the
        same in-flight stop instead of spawning a second one.
        """
        budget = self._listener_stop_timeout if timeout_seconds is None else float(timeout_seconds)
        thread = self._begin_listener_stop(budget)
        self._finish_listener_stop(thread, budget)

    def _begin_listener_stop(self, budget: float) -> threading.Thread:
        if not (0 < budget <= 60):
            raise ValueError("listener stop timeout must be in (0, 60]")
        thread = self._listener_stop_thread
        if thread is None or not thread.is_alive():
            self._listener_stop_error = None
            def _run():
                try:
                    self._listener.stop(timeout_seconds=budget)
                except BaseException as exc:  # surfaced to the caller below
                    self._listener_stop_error = exc
            thread = threading.Thread(target=_run, name="guardian-listener-stop", daemon=True)
            self._listener_stop_thread = thread
            thread.start()
        return thread

    def _finish_listener_stop(self, thread: threading.Thread, budget: float) -> None:
        thread.join(budget)
        if thread.is_alive():
            raise GuardianServiceHostError(
                "IPC listener stop timed out; STOPPED is unconfirmed and listener state is UNKNOWN")
        self._listener_stop_thread = None
        if self._listener_stop_error is not None:
            error, self._listener_stop_error = self._listener_stop_error, None
            raise error

    def _activate_listener(self) -> None:
        with self._state_lock:
            lease = self._lease
            if lease is None:
                raise GuardianServiceHostError("cannot start IPC listener without an owner lease")
        lease.assert_current()
        instance_id = lease.guardian_instance_id
        owner_generation = lease.owner_generation

        # start() may create an external listener and then raise. Mark the
        # operation as potentially active before crossing that side-effect
        # boundary so every failure path knows compensation is mandatory.
        with self._state_lock:
            self._listener_started = True
        try:
            self._listener.start(instance_id, owner_generation)
        except BaseException as start_error:
            try:
                # stop() is required to be idempotent and its successful return
                # is the injected contract's explicit shutdown confirmation.
                self._stop_listener_bounded()
            except BaseException as stop_error:
                with self._state_lock:
                    self._listener_started = True
                    self._state = GuardianServiceHostState.FENCED
                raise GuardianServiceHostError(
                    "listener startup failed and compensating stop was not confirmed; "
                    "listener state is UNKNOWN and Host remains FENCED"
                ) from start_error
            with self._state_lock:
                self._listener_started = False
                self._state = GuardianServiceHostState.FAILED
            raise GuardianServiceHostError(
                "listener startup failed; compensating stop was confirmed"
            ) from start_error

        try:
            # Close the race where the durable fence is lost during listener startup.
            lease.assert_current()
        except BaseException as exc:
            # G-11: BaseException (KeyboardInterrupt/SystemExit) also gets
            # the compensating listener stop, then propagates unwrapped.
            try:
                self._stop_listener_bounded()
                with self._state_lock:
                    self._listener_started = False
                    self._state = GuardianServiceHostState.FENCED
            except BaseException:
                with self._state_lock:
                    self._listener_started = True
                    self._state = GuardianServiceHostState.FENCED
            if not isinstance(exc, Exception):
                raise
            raise GuardianServiceHostError("owner fence was lost during IPC listener startup") from exc
        # P0-F: start() returning is not proof of an accept surface. The
        # listener must observably report ACCEPTING/accepting before the
        # host publishes READY; otherwise compensate exactly like a failed
        # start and fail closed.
        listener_state, listener_accepting, _ = _read_listener_surface(self._listener)
        if listener_state is not GuardianListenerState.ACCEPTING or listener_accepting is not True:
            try:
                self._stop_listener_bounded()
            except BaseException:
                with self._state_lock:
                    self._listener_started = True
                    self._state = GuardianServiceHostState.FENCED
                raise GuardianServiceHostError(
                    "listener did not confirm ACCEPTING after start and compensating "
                    "stop was not confirmed; listener state is UNKNOWN and Host remains FENCED")
            with self._state_lock:
                self._listener_started = False
                self._state = GuardianServiceHostState.FAILED
            raise GuardianServiceHostError(
                "listener did not confirm ACCEPTING after start; compensating stop was confirmed")
        with self._state_lock:
            self._state = GuardianServiceHostState.READY

    def owner_fence_lost(self) -> GuardianServiceHostReport:
        """Fail closed after a fence-loss notification; never release a stale lease.

        G-05: every step's outcome is recorded and exposed in the returned
        report (fence_*_confirmed / fence_errors) instead of being swallowed.
        Calling this again while FENCED is the retry entry point: steps that
        already confirmed are not repeated, unconfirmed steps are retried
        (the listener stop reuses any in-flight stop thread). The stale
        lease is retained in all cases.
        """
        with self._lifecycle_lock:
            with self._state_lock:
                if (self._state is GuardianServiceHostState.STOPPED
                        and self._lease is None and not self._listener_started):
                    # P0-F: a late fence notification (e.g. the resource
                    # supervisor's quarantine callback) after a clean stop
                    # must not resurrect a stopped host into FENCED or
                    # re-stop already-stopped components. There is no lease
                    # and no accept surface left to fence. A durable
                    # quarantine is still caught by start()'s preexisting-
                    # fence check via supervisor.quarantine_fenced.
                    return self.report()
                self._state = GuardianServiceHostState.FENCED
                listener_started = self._listener_started
            errors: list[str] = []
            # Initiate the physical listener stop first (G-03), but publish
            # the fence to the dispatch gate while its bounded drain runs:
            # readiness must be observable immediately, not only after the
            # drain, because a future done-callback running this method
            # races waiters on that future. Every step is attempted even
            # if an earlier one fails, so a gate/supervisor failure can
            # never skip stopping the accept surface.
            stop_thread = None
            if listener_started:
                try:
                    stop_thread = self._begin_listener_stop(self._listener_stop_timeout)
                except Exception as exc:
                    errors.append(f"IPC listener stop could not start ({type(exc).__name__}: {exc})")
                    with self._state_lock:
                        self._fence_listener_stop_confirmed = False
            if self._readiness_gate is not None and self._fence_gate_confirmed is not True:
                try:
                    self._readiness_gate.owner_fence_lost()
                except Exception as exc:
                    errors.append(f"readiness gate fence unconfirmed ({type(exc).__name__}: {exc})")
                    with self._state_lock:
                        self._fence_gate_confirmed = False
                else:
                    with self._state_lock:
                        self._fence_gate_confirmed = True
            if stop_thread is not None:
                try:
                    self._finish_listener_stop(stop_thread, self._listener_stop_timeout)
                except Exception as exc:
                    # Retain the lease reference and fenced state; do not claim
                    # listener shutdown or permit a replacement owner. The
                    # failure is observable and retryable via this method.
                    errors.append(f"IPC listener stop unconfirmed ({type(exc).__name__}: {exc})")
                    with self._state_lock:
                        self._fence_listener_stop_confirmed = False
                else:
                    with self._state_lock:
                        self._listener_started = False
                        self._fence_listener_stop_confirmed = True
            if self._fence_supervisor_confirmed is not True:
                try:
                    self._supervisor.stop_accepting()
                except Exception as exc:
                    errors.append(f"supervisor stop unconfirmed ({type(exc).__name__}: {exc})")
                    with self._state_lock:
                        self._fence_supervisor_confirmed = False
                else:
                    with self._state_lock:
                        self._fence_supervisor_confirmed = True
            with self._state_lock:
                if errors:
                    self._fence_errors = tuple(errors)
                elif (self._fence_listener_stop_confirmed is not False
                        and self._fence_gate_confirmed is not False
                        and self._fence_supervisor_confirmed is not False):
                    self._fence_errors = ()
            return self.report()

    def stop(self, timeout_seconds: float | None = None) -> GuardianServiceHostReport:
        """Stop order (G-03): listener (physical accept surface) first, then
        readiness gate, then supervisor, then lease release. Every step is
        attempted even if an earlier step fails; failures are aggregated and
        the lease is retained unless every step confirmed."""
        with self._lifecycle_lock:
            with self._state_lock:
                if self._state is GuardianServiceHostState.STOPPED:
                    return self.report()
                if self._state is GuardianServiceHostState.FENCED:
                    raise GuardianServiceHostError("FENCED state cannot be cleared by stop; explicit recovery and audit required")
                self._state = GuardianServiceHostState.STOPPING
                lease = self._lease
                listener_started = self._listener_started
            errors: list[tuple[str, BaseException]] = []
            if listener_started:
                try:
                    self._stop_listener_bounded(timeout_seconds)
                except BaseException as exc:
                    errors.append(("IPC listener stop is unconfirmed", exc))
                else:
                    with self._state_lock:
                        self._listener_started = False
            if self._readiness_gate is not None:
                try:
                    self._readiness_gate.stop_accepting()
                except BaseException as exc:
                    errors.append(("additional readiness gate did not confirm stop", exc))
            try:
                self._supervisor.stop_accepting()
            except BaseException as exc:
                errors.append(("Supervisor did not confirm stop", exc))
            if errors:
                with self._state_lock:
                    self._state = GuardianServiceHostState.FAILED
                for _name, exc in errors:
                    if not isinstance(exc, Exception):
                        raise exc
                detail = "; ".join(f"{name} ({type(exc).__name__}: {exc})" for name, exc in errors)
                raise GuardianServiceHostError(
                    f"Guardian host stop incomplete: {detail}; owner lease retained") from errors[0][1]
            if lease is not None:
                try:
                    lease.assert_current()
                    lease.release()
                except Exception as exc:
                    with self._state_lock:
                        self._state = GuardianServiceHostState.FAILED
                    raise GuardianServiceHostError("owner lease release is unconfirmed; lease reference retained") from exc
            with self._state_lock:
                self._lease = None
                self._state = GuardianServiceHostState.STOPPED
                self._last_recovery = None
            return self.report()
