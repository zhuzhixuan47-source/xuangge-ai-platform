"""Offline recovery classifier for durable Guardian dispatch intents.

No OS probing, TPM access, service startup, or automatic handler replay occurs here.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import threading

from .guardian_authorization import AuthorizationError, GuardianAuthorizationLedger


@dataclass(frozen=True)
class RecoveryFenceProof:
    guardian_instance_id: str
    owner_generation: int
    evidence_sha256: str


@dataclass(frozen=True)
class DispatchRecoveryReport:
    outcomes: tuple[tuple[str, str, str], ...]


class RecoverySupervisorState(str, Enum):
    READY = "READY"
    RECOVERY_ONLY = "RECOVERY_ONLY"


class GuardianRecoverySupervisor:
    """Classifies durable intents after a new owner fence has been established."""

    def __init__(self, ledger: GuardianAuthorizationLedger):
        if not isinstance(ledger, GuardianAuthorizationLedger):
            raise TypeError("GuardianAuthorizationLedger required")
        self._ledger=ledger
        self._lock=threading.RLock()
        self._state=RecoverySupervisorState.READY

    @property
    def state(self):
        with self._lock:
            return self._state

    def inspect(self):
        """Read-only blockers; does not mutate or submit work.

        Pending PREPARED/CLAIMED/RUNNING intents plus unresolved
        UNKNOWN_QUARANTINED intents (P0-G): an UNKNOWN outcome blocks every
        later composition until an audited resolution is recorded, not
        only the process that classified it.
        """
        return (self._ledger.dispatch_recovery_candidates()
                + self._ledger.unresolved_unknown_dispatch_intents())

    def resolve_unknown_after_audit(self, request_id: str, *,
            audit_record_id: str, evidence_sha256: str) -> bool:
        """Operator entry point: record audited UNKNOWN resolution.

        This supervisor instance stays RECOVERY_ONLY (one-shot); recovery
        is a fresh composition after the audit, mirroring the readiness
        gate. The handler is never replayed.
        """
        with self._lock:
            return self._ledger.resolve_unknown_dispatch_intent_after_audit(
                request_id, audit_record_id=audit_record_id,
                evidence_sha256=evidence_sha256)

    def reconcile_after_restart(self, proof: RecoveryFenceProof) -> DispatchRecoveryReport:
        with self._lock:
            if self._state is RecoverySupervisorState.RECOVERY_ONLY:
                raise AuthorizationError("recovery supervisor is fenced; explicit audited recovery is required")
            if not isinstance(proof,RecoveryFenceProof):
                raise AuthorizationError("explicit RecoveryFenceProof is required")
            try:
                outcomes=self._ledger.reconcile_dispatch_intents_after_restart(
                    proof.guardian_instance_id,proof.owner_generation,proof.evidence_sha256)
            except BaseException:
                self._state=RecoverySupervisorState.RECOVERY_ONLY
                raise
            if (any(item[2]=="UNKNOWN_QUARANTINED" for item in outcomes)
                    or self._ledger.unresolved_unknown_dispatch_intents()):
                # P0-G: a previously quarantined UNKNOWN that no audit has
                # resolved blocks this composition too; classifying nothing
                # new does not prove the earlier effect never happened.
                self._state=RecoverySupervisorState.RECOVERY_ONLY
            return DispatchRecoveryReport(outcomes)
