"""Fail-closed orchestration for a provisioned TPM NV owner epoch anchor.

This module defines an injected backend boundary only. It contains no TPM
transport, provisioning, Windows Mutex, process-query, SCM, or IPC code.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from .guardian_owner_store import (
    AnchorBinding,
    GuardianOwnerCommitUncertain,
    GuardianOwnerStore,
    OwnerRecord,
)


class AnchorCoordinatorError(RuntimeError):
    """The owner generation cannot be safely acquired."""


class AnchorQuarantined(AnchorCoordinatorError):
    """An anchor integrity or monotonicity check failed."""

    quarantine_persistence_failed = False


class AnchorQuarantinePersistenceFailure(AnchorQuarantined):
    """Quarantine could not be durably committed; the whole Guardian must fence."""

    quarantine_persistence_failed = True


class PriorOwnerStillAlive(AnchorCoordinatorError):
    """The durable prior owner is still the same live process instance."""


class PriorOwnerIdentityUnknown(AnchorCoordinatorError):
    """The prior process identity could not be established."""


class AnchorCommitUncertain(AnchorCoordinatorError):
    """SQLite outcome is uncertain; caller MUST NOT issue an owner lease."""


class ObserverDisposition(Enum):
    MATCH = "MATCH"
    PID_REUSED = "PID_REUSED"
    NOT_FOUND = "NOT_FOUND"
    UNKNOWN = "UNKNOWN"


class TpmNvCounterBackend(Protocol):
    """Injected TPM backend; increment returns command acknowledgement only."""

    def read_binding(self) -> AnchorBinding: ...
    def read_counter(self) -> int: ...
    def increment(self) -> None: ...


class MutexOwnershipGuard(Protocol):
    """Injected proof boundary for a real same-thread Global Mutex owner."""

    def assert_owned_by_current_thread(self) -> None: ...


class ProcessInstanceObserver(Protocol):
    """Queries the durable prior process identity; callers supply no exit flag."""

    def query(
        self,
        *,
        pid: int,
        process_creation_filetime: int,
        guardian_instance_id: str,
        owner_instance_id: str,
    ) -> ObserverDisposition: ...


@dataclass(frozen=True)
class OwnerGenerationResult:
    record: OwnerRecord
    prior_anchor_counter: int
    new_anchor_counter: int


class TpmOwnerGenerationCoordinator:
    """Coordinates TPM NV monotonicity with the SQLite owner metadata store.

    The caller must acquire the real cross-process mutex before calling.
    This class never creates a lease. Its successful result is only a durable
    OwnerRecord; a separate, audited owner-thread fence must decide whether a
    Lease may be constructed.
    """

    def __init__(
        self,
        *,
        store: GuardianOwnerStore,
        tpm: TpmNvCounterBackend,
        mutex_guard: MutexOwnershipGuard,
        process_observer: ProcessInstanceObserver,
    ) -> None:
        self._store = store
        self._tpm = tpm
        self._mutex = mutex_guard
        self._observer = process_observer

    @staticmethod
    def _validate_counter(value: object, *, label: str) -> int:
        if type(value) is not int or value < 0 or value > 0xFFFFFFFFFFFFFFFF:
            raise AnchorQuarantined(f"{label} is not a valid unsigned TPM NV counter")
        return value

    def _persist_quarantine_if_possible(self, prior: OwnerRecord | None) -> str:
        if prior is None or prior.owner_instance_id is None or prior.owner_generation < 1:
            return "NOT_APPLICABLE_NO_PRIOR_OWNER"
        if prior.state not in {"ACTIVE", "RELEASE_INTENT"}:
            return "NOT_APPLICABLE_PRIOR_STATE"
        try:
            # Quarantine is a durable owner-state mutation: never attempt it
            # after losing the same-thread mutex ownership proof.
            self._mutex.assert_owned_by_current_thread()
            self._store.mark_quarantined(
                owner_generation=prior.owner_generation,
                owner_instance_id=prior.owner_instance_id,
                before_commit=self._mutex.assert_owned_by_current_thread,
            )
            return "PERSISTED"
        except Exception as exc:
            return f"NOT_PERSISTED:{type(exc).__name__}"

    def _quarantine(self, prior: OwnerRecord | None, reason: str) -> None:
        persistence = self._persist_quarantine_if_possible(prior)
        error_type = (AnchorQuarantinePersistenceFailure
                      if persistence.startswith("NOT_PERSISTED:")
                      else AnchorQuarantined)
        raise error_type(f"{reason}; quarantine_persistence={persistence}")

    def acquire_generation(
        self,
        *,
        owner_instance_id: str,
        guardian_instance_id: str,
        pid: int,
        process_creation_filetime: int,
    ) -> OwnerGenerationResult:
        # A newly acquired abandoned mutex may prove handle/thread ownership,
        # but owner operations remain fenced until the prior process is queried.
        low_level_assert = getattr(self._mutex, "assert_mutex_held_by_current_thread", None)
        if callable(low_level_assert):
            low_level_assert()
        else:
            self._mutex.assert_owned_by_current_thread()

        stored_binding = self._store.get_binding()
        prior = self._store.get_owner_record()
        if stored_binding is None:
            self._quarantine(prior, "provisioned TPM anchor binding is missing")
        if prior is None:
            self._quarantine(None, "durable owner state is missing; reconstruction is forbidden")

        if prior.state == "QUARANTINED":
            raise AnchorQuarantined("durable owner state is already quarantined")
        if prior.state not in {"UNOWNED", "ACTIVE", "RELEASE_INTENT"}:
            self._quarantine(prior, "durable owner state has an unknown state")
        if prior.state == "UNOWNED":
            if any(value is not None for value in (
                prior.owner_instance_id, prior.guardian_instance_id, prior.pid,
                prior.process_creation_filetime
            )):
                self._quarantine(prior, "UNOWNED record contains owner identity fields")
            if prior.owner_generation != 0:
                self._quarantine(prior, "UNOWNED record has a nonzero epoch")
        else:
            if (prior.owner_instance_id is None or prior.guardian_instance_id is None
                    or prior.pid is None or prior.process_creation_filetime is None):
                self._quarantine(prior, "prior owner identity is incomplete")
            reconcile_with_observer = getattr(self._mutex, "reconcile_with_observer", None)
            if callable(reconcile_with_observer):
                # The concrete Windows guard performs the observer query itself,
                # binding its result to this exact mutex acquisition and identity.
                disposition = reconcile_with_observer()
            else:
                disposition = self._observer.query(
                    pid=prior.pid,
                    process_creation_filetime=prior.process_creation_filetime,
                    guardian_instance_id=prior.guardian_instance_id,
                    owner_instance_id=prior.owner_instance_id,
                )
            if type(disposition) is not ObserverDisposition:
                raise PriorOwnerIdentityUnknown("observer returned an untyped identity result")
            if disposition is ObserverDisposition.MATCH:
                raise PriorOwnerStillAlive("prior Guardian process instance is still alive")
            if disposition not in {ObserverDisposition.PID_REUSED, ObserverDisposition.NOT_FOUND}:
                raise PriorOwnerIdentityUnknown("prior Guardian process identity is UNKNOWN")

        # This second assertion is the operation gate: an abandoned mutex with
        # missing prior identity (including UNOWNED metadata) cannot reach TPM.
        if callable(getattr(self._mutex, "reconcile_with_observer", None)):
            self._mutex.assert_owned_by_current_thread()

        try:
            observed_binding = self._tpm.read_binding()
            observed_binding.validate()
            if observed_binding != stored_binding:
                self._quarantine(prior, "TPM NV identity does not match immutable SQLite binding")
            before = self._validate_counter(self._tpm.read_counter(), label="pre-increment NV_Read")
            if prior.owner_generation > before:
                self._quarantine(prior, "SQLite owner epoch exceeds TPM NV counter")

            self._mutex.assert_owned_by_current_thread()
            increment_result = self._tpm.increment()
            if increment_result is not None:
                self._quarantine(prior, "TPM NV_Increment backend violated acknowledgement-only contract")
            after_binding = self._tpm.read_binding()
            after_binding.validate()
            if after_binding != stored_binding:
                self._quarantine(prior, "TPM NV identity changed during owner generation")
            after = self._validate_counter(self._tpm.read_counter(), label="post-increment NV_Read")
            if after != before + 1:
                self._quarantine(prior, "TPM NV counter did not advance by exactly one")

            self._mutex.assert_owned_by_current_thread()
            record = self._store.commit_new_owner(
                binding=stored_binding,
                expected_db_generation=prior.owner_generation,
                prior_anchor_counter=before,
                new_anchor_counter=after,
                expected_prior_owner_instance_id=prior.owner_instance_id,
                owner_instance_id=owner_instance_id,
                guardian_instance_id=guardian_instance_id,
                pid=pid,
                process_creation_filetime=process_creation_filetime,
                before_commit=self._mutex.assert_owned_by_current_thread,
            )
            return OwnerGenerationResult(record, before, after)
        except GuardianOwnerCommitUncertain as exc:
            raise AnchorCommitUncertain(
                "SQLite COMMIT outcome is uncertain; no owner lease may be issued"
            ) from exc
        except AnchorQuarantined:
            raise
        except (PriorOwnerStillAlive, PriorOwnerIdentityUnknown):
            raise
        except Exception as exc:
            self._quarantine(prior, f"TPM/owner generation operation failed closed: {type(exc).__name__}")
