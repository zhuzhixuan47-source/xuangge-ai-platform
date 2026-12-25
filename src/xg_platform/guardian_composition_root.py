"""Offline-only Guardian Composition Root with dual durable recovery gates.

The proof provider in this module is explicitly Fake-only. This is not a
production TPM/Win32/SCM composition and must never start a real service.
"""
from __future__ import annotations

import hashlib
from concurrent.futures import Future
from enum import Enum
from typing import Any

from .guardian_authorization import (
    AuthorizationError, DispatchPrepareResult, GuardianAuthorizationLedger,
    SignedAuthorizationTicket,
)
from .guardian_authenticated_session import (
    EstablishedSessionContext, GuardianSessionAuthority,
)
from .guardian_dispatcher import GuardianDispatcher, GuardianDispatcherState, DispatchSubmission
from .guardian_ledger import GuardianLedger
from .guardian_recovery_supervisor import (
    GuardianRecoverySupervisor as DispatchRecoverySupervisor,
    RecoveryFenceProof, RecoverySupervisorState,
)
from .guardian_runtime import (
    GuardianRecoverySupervisor as ResourceRecoverySupervisor, GuardianRuntimeError,
    GuardianRuntimeState,
)
from .guardian_owner_fence import GuardianOwnerThreadFence, GuardianOwnerFenceState
from .guardian_owner_thread import GuardianOwnerThread, OwnerThreadState
from .guardian_service_host import GuardianServiceHost, GuardianServiceHostReport, GuardianServiceHostState


class GuardianCompositionError(RuntimeError):
    pass


def _fence_before_future_completion(inner: Future, should_fence, fence) -> Future:
    """Return a Future that completes only after any required fence ran.

    concurrent.futures wakes result() waiters before done-callbacks run, so
    fencing from a plain done-callback races the waiter: it can observe the
    failure while host/readiness state has not advanced yet. Completing this
    outer Future from inside the callback, after fence(), makes the fenced
    state happen-before any waiter on the returned Future wakes.
    """
    outer: Future = Future()

    def _complete(done: Future) -> None:
        try:
            if should_fence():
                fence()
        finally:
            if outer.done():
                return
            if done.cancelled():
                outer.cancel()
                return
            error = done.exception()
            if error is not None:
                outer.set_exception(error)
            else:
                outer.set_result(done.result())

    def _propagate_cancel(done: Future) -> None:
        if done.cancelled():
            inner.cancel()

    outer.add_done_callback(_propagate_cancel)
    inner.add_done_callback(_complete)
    return outer


class CompositionReadiness(str, Enum):
    STOPPED = "STOPPED"
    RECOVERING_AUTHORIZATION = "RECOVERING_AUTHORIZATION"
    READY = "READY"
    RECOVERY_ONLY = "RECOVERY_ONLY"
    FENCED = "FENCED"


class FakeRecoveryFenceProofProvider:
    """Deterministic offline test proof; SHA-256 is not a TPM/Mutex attestation."""

    def create(self, lease: Any) -> RecoveryFenceProof:
        payload = f"FAKE|{lease.guardian_instance_id}|{lease.owner_generation}|{lease.owner_instance_id}".encode("ascii")
        return RecoveryFenceProof(
            guardian_instance_id=lease.guardian_instance_id,
            owner_generation=lease.owner_generation,
            evidence_sha256=hashlib.sha256(payload).hexdigest(),
        )


class _DispatchReadinessGate:
    def __init__(self, *, owner_fence: GuardianOwnerThreadFence,
                 authorization_ledger: GuardianAuthorizationLedger,
                 guardian_ledger: GuardianLedger,
                 dispatch_supervisor: DispatchRecoverySupervisor,
                 key_provider: Any, proof_provider: FakeRecoveryFenceProofProvider,
                 session_authority: GuardianSessionAuthority):
        self._owner_fence=owner_fence
        self._authorization_ledger=authorization_ledger
        self._guardian_ledger=guardian_ledger
        self._dispatch_supervisor=dispatch_supervisor
        self._key_provider=key_provider
        self._proof_provider=proof_provider
        self._session_authority=session_authority
        self._dispatcher: GuardianDispatcher | None=None
        self._state=CompositionReadiness.STOPPED
        self._stop_requested=False

    @property
    def state(self):
        return self._state

    @property
    def dispatcher(self):
        return self._dispatcher

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    @property
    def dispatch_supervisor(self) -> DispatchRecoverySupervisor:
        return self._dispatch_supervisor

    def start(self, lease) -> bool:
        if self._stop_requested:
            # G-04 one-shot: a stopped gate never restarts in-process. The
            # RECOVERY_ONLY state means unknown dispatch outcomes must not
            # be replayed here; recovery requires a fresh composition.
            raise GuardianCompositionError(
                "dispatch readiness gate is one-shot and was already stopped; "
                "construct a new GuardianCompositionRoot to restart")
        if self._state is CompositionReadiness.FENCED:
            raise GuardianCompositionError("dispatch readiness gate is FENCED")
        if self._state is CompositionReadiness.RECOVERY_ONLY:
            return False
        self._state=CompositionReadiness.RECOVERING_AUTHORIZATION
        owner_thread=self._owner_fence.owner_thread
        if (not self._owner_fence.dispatch_capable or not isinstance(owner_thread,GuardianOwnerThread)
                or not owner_thread.dispatch_only or owner_thread.state is not OwnerThreadState.READY
                or not owner_thread.worker_alive):
            self._state=CompositionReadiness.FENCED
            raise GuardianCompositionError("OwnerFence and Dispatcher do not share one READY dispatch-only OwnerThread")
        try:
            self._authorization_ledger.verify_integrity()
            self._guardian_ledger.verify_integrity()
            proof=self._proof_provider.create(lease)
            if not isinstance(proof,RecoveryFenceProof):
                raise GuardianCompositionError("explicit RecoveryFenceProof is required")
            if (proof.guardian_instance_id!=lease.guardian_instance_id
                    or proof.owner_generation!=lease.owner_generation):
                raise GuardianCompositionError("recovery proof does not bind to the current Owner Lease")
            self._dispatch_supervisor.reconcile_after_restart(proof)
            if (self._dispatch_supervisor.state is not RecoverySupervisorState.READY
                    or self._dispatch_supervisor.inspect()):
                self._state=CompositionReadiness.RECOVERY_ONLY
                return False
            dispatcher=GuardianDispatcher(
                self._authorization_ledger, owner_thread, self._key_provider,
                self._session_authority,
            )
            if dispatcher.owner_thread is not owner_thread:
                raise GuardianCompositionError("Dispatcher OwnerThread identity differs from OwnerFence")
            self._dispatcher=dispatcher
            self._state=CompositionReadiness.READY
            return True
        except BaseException:
            if self._state is not CompositionReadiness.FENCED:
                self._state=CompositionReadiness.FENCED
            raise

    def retry(self, lease) -> bool:
        # A recovery-only/unknown outcome is never auto-replayed in this process.
        return self._state is CompositionReadiness.READY

    def stop_accepting(self) -> None:
        self._stop_requested=True
        if self._dispatcher is not None:
            self._dispatcher.stop_accepting()
        if self._state is not CompositionReadiness.FENCED:
            self._state=CompositionReadiness.RECOVERY_ONLY

    def owner_fence_lost(self) -> None:
        if self._dispatcher is not None:
            self._dispatcher.stop_accepting()
        self._state=CompositionReadiness.FENCED


class _GuardedDispatcherFacade:
    """Public dispatch capability; every call is revalidated against Host readiness."""

    def __init__(self, root: "GuardianCompositionRoot"):
        self._root = root

    @property
    def state(self):
        dispatcher = self._root._dispatch_gate.dispatcher
        if dispatcher is None:
            return None
        host_state = self._root._host.state
        if (host_state is not GuardianServiceHostState.READY
                or self._root._dispatch_gate.state is not CompositionReadiness.READY):
            return GuardianDispatcherState.RECOVERY_ONLY
        return dispatcher.state


    def dispatch(self, ticket: SignedAuthorizationTicket, session: EstablishedSessionContext,
                 payload: bytes) -> DispatchSubmission:
        return self._root.dispatch(ticket, session, payload)


class GuardianCompositionRoot:
    """The only offline composition entry point allowed to publish Listener READY.

    The caller must construct GuardianOwnerThreadFence with dispatch_handlers
    and the three Authorization Ledger CAS callbacks. The fence then owns one
    dispatch_only GuardianOwnerThread; the Dispatcher is created after lease
    acquisition against that exact same object.

    Lifecycle is explicitly one-shot (G-04): once started and then stopped,
    this root can never restart in-process. The readiness gate's
    RECOVERY_ONLY state means unknown dispatch outcomes are never replayed
    in this process, and the dispatcher/owner fence are irreversible, so a
    restart means constructing a new GuardianCompositionRoot (with fresh
    one-shot components) and reconciling durable state there. start() after
    stop() raises GuardianCompositionError instead of silently stalling in
    RECOVERY_ONLY with retry_recovery() returning False forever.
    """

    def __init__(self, *, owner_fence: GuardianOwnerThreadFence,
                 authorization_ledger: GuardianAuthorizationLedger,
                 guardian_ledger: GuardianLedger,
                 dispatch_supervisor: DispatchRecoverySupervisor,
                 resource_supervisor: ResourceRecoverySupervisor,
                 listener: Any, key_provider: Any,
                 proof_provider: FakeRecoveryFenceProofProvider,
                 session_authority: GuardianSessionAuthority):
        if not isinstance(owner_fence,GuardianOwnerThreadFence):
            raise TypeError("GuardianOwnerThreadFence required")
        if not isinstance(authorization_ledger,GuardianAuthorizationLedger):
            raise TypeError("GuardianAuthorizationLedger required")
        if not isinstance(guardian_ledger,GuardianLedger):
            raise TypeError("GuardianLedger required")
        if not isinstance(dispatch_supervisor,DispatchRecoverySupervisor):
            raise TypeError("dispatch RecoverySupervisor required")
        if not isinstance(resource_supervisor,ResourceRecoverySupervisor):
            raise TypeError("resource RecoverySupervisor required")
        if not isinstance(proof_provider,FakeRecoveryFenceProofProvider):
            raise TypeError("offline Composition Root requires explicit FakeRecoveryFenceProofProvider")
        if not isinstance(session_authority, GuardianSessionAuthority):
            raise TypeError("GuardianSessionAuthority required")
        if not owner_fence.dispatch_capable:
            raise GuardianCompositionError("OwnerFence must be configured with dispatch handlers and durable CAS callbacks")
        self._owner_fence=owner_fence
        self._session_authority=session_authority
        self._authorization_ledger=authorization_ledger
        self._guardian_ledger=guardian_ledger
        self._dispatch_gate=_DispatchReadinessGate(
            owner_fence=owner_fence,authorization_ledger=authorization_ledger,
            guardian_ledger=guardian_ledger,dispatch_supervisor=dispatch_supervisor,
            key_provider=key_provider,proof_provider=proof_provider,
            session_authority=session_authority)
        self._resource_supervisor = resource_supervisor
        self._host=GuardianServiceHost(owner_fence=owner_fence,supervisor=resource_supervisor,
                                       listener=listener,readiness_gate=self._dispatch_gate)
        self._dispatcher_facade = _GuardedDispatcherFacade(self)
        self._one_shot_consumed = False
        resource_supervisor.set_fence_callback(self._host.owner_fence_lost)

    @property
    def state(self) -> GuardianServiceHostState:
        return self._host.state

    @property
    def readiness(self) -> CompositionReadiness:
        return self._dispatch_gate.state

    @property
    def dispatcher(self) -> _GuardedDispatcherFacade | None:
        # Never publish the raw Dispatcher: it bypasses the Host's resource
        # recovery and listener lifecycle gates when retained by callers.
        if self._dispatch_gate.dispatcher is None:
            return None
        return self._dispatcher_facade

    @property
    def one_shot_consumed(self) -> bool:
        """True once this root has been stopped and can never restart."""
        return self._one_shot_consumed or self._dispatch_gate.stop_requested

    def report(self) -> GuardianServiceHostReport:
        """Full composition report (P0-F): host state, listener accept
        surface, per-step fence outcome and lease reconciliation audit id.
        Readiness (dispatch gate) remains the separate `readiness` property;
        both must be READY for dispatch, and report().accepting_requests
        additionally requires the listener to observably accept."""
        return self._host.report()

    def start(self) -> GuardianServiceHostReport:
        if self.one_shot_consumed:
            raise GuardianCompositionError(
                "GuardianCompositionRoot is one-shot and was already stopped; "
                "construct a new GuardianCompositionRoot (with fresh one-shot "
                "components) to restart — in-process restart is not supported")
        return self._host.start()

    def retry_recovery(self) -> GuardianServiceHostReport:
        return self._host.retry_recovery()

    def dispatch(self, ticket: SignedAuthorizationTicket, session: EstablishedSessionContext,
                 payload: bytes) -> DispatchSubmission:
        # Fail fast while lifecycle transitions are in progress. If READY was
        # observed, acquire the same lifecycle lock used by start/stop and
        # recheck under it so gate closure and queue submission are serialized.
        if self._host.state is not GuardianServiceHostState.READY:
            raise GuardianCompositionError("Composition Root is not READY; dispatch is disabled")
        lifecycle_lock = self._host._lifecycle_lock
        if not lifecycle_lock.acquire(blocking=False):
            raise GuardianCompositionError("Host lifecycle transition is in progress; dispatch is disabled")
        try:
            # The supervisor keeps its readiness lock held through queue admission.
            # A concurrent quarantine latch therefore either wins first and blocks
            # this dispatch, or observes an already-admitted dispatch afterward.
            with self._resource_supervisor.dispatch_admission():
                if (self._host.state is not GuardianServiceHostState.READY
                        or self._dispatch_gate.state is not CompositionReadiness.READY):
                    raise GuardianCompositionError(
                        "Host and dispatch gate must both be READY; dispatch is disabled"
                    )
                owner_thread=self._owner_fence.owner_thread
                if (self._owner_fence.state is not GuardianOwnerFenceState.OWNED
                        or owner_thread is None
                        or self._owner_fence.owner_thread_state is not OwnerThreadState.READY
                        or not self._owner_fence.owner_thread_alive):
                    # A worker can self-fence after a handler/guard failure without a
                    # synchronous callback into ServiceHost. Convert that observation
                    # into a host-wide fence before accepting another request.
                    self._host.owner_fence_lost()
                    raise GuardianCompositionError("OwnerFence/OwnerThread is no longer READY; host fenced")
                dispatcher=self._dispatch_gate.dispatcher
                if dispatcher is None:
                    raise GuardianCompositionError("Dispatcher was not composed after both recovery gates")
                try:
                    submission=dispatcher.dispatch(ticket,session,payload)
                except BaseException:
                    # P0-G: a submission failure that fences the dispatcher
                    # (queue full, owner submit failure) must fence the
                    # whole composition synchronously; otherwise the host
                    # keeps reporting READY/accepting while dispatch is
                    # dead. Plain authorization rejections leave the
                    # dispatcher READY and do not fence the host.
                    if dispatcher.state is not GuardianDispatcherState.READY:
                        self._host.owner_fence_lost()
                    raise
                if (submission.result is DispatchPrepareResult.COMMIT_UNCERTAIN
                        or dispatcher.state is not GuardianDispatcherState.READY):
                    # Commit outcome unknown: design contract is Guardian
                    # enters FENCED/RECOVERY_ONLY and reconciles by
                    # request_id after restart, never keeps accepting.
                    self._host.owner_fence_lost()
                if submission.future is not None:
                    # The returned Future must not complete before the host
                    # fence is observable: a waiter that sees the handler
                    # failure must already see host FENCED, readiness FENCED
                    # and the listener stopped. The fence runs on the owner
                    # thread inside the inner future's callback; it blocks
                    # only on the lifecycle lock, which dispatch() releases
                    # without waiting on the future, so no deadlock cycle.
                    def owner_worker_failed():
                        return (self._owner_fence.owner_thread_state is not OwnerThreadState.READY
                                or not self._owner_fence.owner_thread_alive)
                    fenced_future=_fence_before_future_completion(
                        submission.future, owner_worker_failed, self._host.owner_fence_lost)
                    return DispatchSubmission(submission.result, fenced_future)
                return submission
        except GuardianRuntimeError as exc:
            raise GuardianCompositionError(
                "Resource recovery supervisor is not READY; dispatch is disabled"
            ) from exc
        finally:
            lifecycle_lock.release()

    def resolve_unknown_dispatch_after_audit(self, request_id: str, *,
            audit_record_id: str, evidence_sha256: str) -> bool:
        """Operator recovery for a quarantined UNKNOWN dispatch (P0-G).

        Records the audited resolution in the durable ledger; this root
        stays RECOVERY_ONLY/one-shot and the handler is never replayed.
        A fresh composition may start only after every UNKNOWN is resolved.
        """
        return self._dispatch_gate.dispatch_supervisor.resolve_unknown_after_audit(
            request_id, audit_record_id=audit_record_id,
            evidence_sha256=evidence_sha256)

    def owner_fence_lost(self) -> GuardianServiceHostReport:
        return self._host.owner_fence_lost()

    def stop(self, timeout_seconds: float | None = None) -> GuardianServiceHostReport:
        # Stopping a never-started root is a no-op and does not consume it;
        # stopping after any start attempt consumes the one shot even if
        # the stop itself fails partway. timeout_seconds bounds the
        # listener stop exactly as in GuardianServiceHost.stop (P0-F: the
        # composition boundary must not hide the bounded-stop budget).
        if self._host.state is not GuardianServiceHostState.STOPPED:
            self._one_shot_consumed = True
        return self._host.stop(timeout_seconds)
