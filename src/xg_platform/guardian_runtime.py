"""Offline Guardian recovery supervisor; no SCM or concrete Win32 operations.

The supervisor is the lifecycle gate around the durable ledger. A separately
implemented trusted OS adapter must prove closure of every resource before a
request can leave quarantine. This module never creates Workers or handles.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Mapping, Protocol

from .guardian_ledger import GuardianLedger, GuardianRequest, OSAdapterEvidence


class GuardianRuntimeError(RuntimeError):
    pass


class GuardianRuntimeState(str, Enum):
    STOPPED = "STOPPED"
    RECOVERY_ONLY = "RECOVERY_ONLY"
    READY = "READY"
    STOPPING = "STOPPING"
    FENCED = "FENCED"


_RESOURCE_KINDS = frozenset({
    "worker_terminated", "pipe_closed", "job_closed", "worker_handles_closed"
})


class TrustedGuardianOSAdapter(Protocol):
    """Trusted adapter contract; production custody/Win32 implementation is separate."""

    def reconcile_closed_resources(
        self, request: GuardianRequest
    ) -> Mapping[str, OSAdapterEvidence]:
        """Return signed current-generation proofs only after OS closure is observed."""
        ...


@dataclass(frozen=True)
class GuardianRecoveryReport:
    attempted: int
    closed: int
    remaining: int
    failures: int
    state: GuardianRuntimeState

    @property
    def accepting_requests(self) -> bool:
        return self.state is GuardianRuntimeState.READY


class GuardianRecoverySupervisor:
    """Keeps the Guardian unavailable until durable recovery is fully reconciled."""

    def __init__(self, ledger: GuardianLedger, os_adapter: TrustedGuardianOSAdapter) -> None:
        self._ledger = ledger
        self._os_adapter = os_adapter
        self._state = (GuardianRuntimeState.FENCED if self._ledger.quarantine_fence_active()
                       else GuardianRuntimeState.STOPPED)
        self._quarantine_fence_durable = self._state is GuardianRuntimeState.FENCED
        self._fence_callback = None
        self._quarantine_latch_lock = threading.Lock()
        self._lock = threading.RLock()
        # Serialize complete reconciliation attempts without blocking stop_accepting().
        self._reconciliation_lock = threading.Lock()

    def set_fence_callback(self, callback) -> None:
        """Bind the composition owner notified on every runtime quarantine transition."""
        if not callable(callback):
            raise TypeError("fence callback must be callable")
        with self._lock:
            if self._fence_callback is not None and self._fence_callback is not callback:
                raise GuardianRuntimeError("runtime fence callback is already bound")
            self._fence_callback = callback

    @property
    def state(self) -> GuardianRuntimeState:
        with self._lock:
            return self._state

    @property
    def accepting_requests(self) -> bool:
        return self.state is GuardianRuntimeState.READY

    @contextmanager
    def dispatch_admission(self):
        """Serialize dispatch admission against quarantine state transitions."""
        with self._lock:
            if self._state is not GuardianRuntimeState.READY or self._quarantine_fence_durable:
                raise GuardianRuntimeError("resource recovery supervisor is not READY")
            yield

    @property
    def quarantine_fenced(self) -> bool:
        with self._lock:
            return self._state is GuardianRuntimeState.FENCED or self._quarantine_fence_durable

    def latch_quarantine_failure(self, reason: str) -> None:
        """Serialize concurrent quarantine transitions and their durable writes."""
        with self._quarantine_latch_lock:
            self._latch_quarantine_failure_serialized(reason)

    def _latch_quarantine_failure_serialized(self, reason: str) -> None:
        """Fence immediately, then persist an independent append-only Guardian latch."""
        with self._lock:
            self._state = GuardianRuntimeState.FENCED
            callback = self._fence_callback
        # Revoke the composed host/gates before attempting disk I/O. A slow or
        # failed durable write must never leave a READY listener or dispatcher.
        callback_error = None
        if callback is not None:
            try:
                callback()
            except Exception as exc:
                # Callback failure must not skip the independent durable latch.
                callback_error = exc
        # Always attempt durable quarantine persistence, even when notification
        # fails. This ledger is an independent safety record.
        try:
            self._ledger.latch_quarantine_fence(reason)
        except Exception as persist_error:
            with self._lock:
                self._state = GuardianRuntimeState.FENCED
            if callback_error is not None:
                raise ExceptionGroup(
                    "runtime fence callback and durable quarantine persistence both failed",
                    [callback_error, persist_error],
                )
            raise
        with self._lock:
            self._quarantine_fence_durable = True
        if callback_error is not None:
            raise GuardianRuntimeError(
                "runtime fence callback failed; durable quarantine latch was persisted"
            ) from callback_error

    def record_quarantine_recovery_audit(self, audit_record_id: str, evidence_sha256: str) -> None:
        """Serialize audit creation against latch and explicit clear transitions."""
        with self._quarantine_latch_lock:
            with self._lock:
                if self._state is not GuardianRuntimeState.FENCED:
                    raise GuardianRuntimeError("recovery audit can be recorded only while FENCED")
            self._ledger.record_quarantine_recovery_audit(audit_record_id, evidence_sha256)

    def clear_quarantine_fence_after_audit(self, audit_record_id: str) -> None:
        """Explicit audited recovery serialized against every new quarantine latch."""
        with self._quarantine_latch_lock:
            with self._lock:
                if self._state is not GuardianRuntimeState.FENCED:
                    raise GuardianRuntimeError("Guardian is not quarantine-fenced")
            self._ledger.clear_quarantine_fence_after_audit(audit_record_id)
            with self._lock:
                self._quarantine_fence_durable = False
                self._state = GuardianRuntimeState.STOPPED

    def start(self) -> GuardianRecoveryReport:
        """Enter recovery-only only when no durable quarantine fence exists."""
        with self._lock:
            if self._state is GuardianRuntimeState.FENCED or self._ledger.quarantine_fence_active():
                self._state = GuardianRuntimeState.FENCED
                self._quarantine_fence_durable = True
                raise GuardianRuntimeError("durable quarantine fence requires explicit recovery and audit")
            if self._state is GuardianRuntimeState.READY:
                return GuardianRecoveryReport(0, 0, self._ledger.active_count(), 0, self._state)
            if self._state is not GuardianRuntimeState.STOPPED:
                raise GuardianRuntimeError("Guardian supervisor cannot start from its current state")
            self._state = GuardianRuntimeState.RECOVERY_ONLY
        try:
            self._ledger.recover_after_restart()
        except Exception:
            return GuardianRecoveryReport(0, 0, self._ledger.active_count(), 1, self.state)
        return self.retry_reconciliation()

    def retry_reconciliation(self) -> GuardianRecoveryReport:
        """Serialize OS reconciliation and never clear a durable quarantine fence."""
        with self._reconciliation_lock:
            with self._lock:
                if self._state is GuardianRuntimeState.FENCED or self._ledger.quarantine_fence_active():
                    self._state = GuardianRuntimeState.FENCED
                    self._quarantine_fence_durable = True
                    raise GuardianRuntimeError("durable quarantine fence blocks reconciliation")
                if self._state is not GuardianRuntimeState.RECOVERY_ONLY:
                    raise GuardianRuntimeError("reconciliation is allowed only in RECOVERY_ONLY")
            attempted = closed = failures = 0
            for request in self._ledger.non_closed_requests():
                attempted += 1
                try:
                    bundle = self._os_adapter.reconcile_closed_resources(request)
                    if not isinstance(bundle, Mapping) or set(bundle) != _RESOURCE_KINDS:
                        raise GuardianRuntimeError("OS adapter did not return the complete resource evidence bundle")
                    self._ledger.close_if_resources_confirmed(
                        request.request_id, evidence_by_resource=dict(bundle)
                    )
                    closed += 1
                except Exception:
                    failures += 1
            remaining = self._ledger.active_count()
            with self._lock:
                # stop_accepting() may run while the adapter is outside _lock.
                # Only the still-active recovery phase may publish READY. STOPPING
                # is terminal for this supervisor instance and must never regress.
                if self._state is GuardianRuntimeState.RECOVERY_ONLY:
                    if remaining == 0 and failures == 0:
                        self._state = GuardianRuntimeState.READY
                    # Otherwise preserve RECOVERY_ONLY.
                state = self._state
            return GuardianRecoveryReport(attempted, closed, remaining, failures, state)

    def stop_accepting(self) -> None:
        with self._lock:
            if self._state in {GuardianRuntimeState.STOPPED, GuardianRuntimeState.FENCED}:
                return
            self._state = GuardianRuntimeState.STOPPING
