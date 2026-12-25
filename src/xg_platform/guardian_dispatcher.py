"""Offline Guardian dispatcher; no production IPC or OS adapter is enabled."""
from __future__ import annotations

import hashlib
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from enum import Enum

from .guardian_authorization import (
    AuthorizationError, DispatchPrepareResult, GuardianAuthorizationLedger,
    SignedAuthorizationTicket,
)
from .guardian_authenticated_session import (
    EstablishedSessionContext, GuardianSessionAuthority,
)
from .guardian_owner_thread import (
    GuardianOwnerThread, OwnerThreadError, _create_dispatcher_submit_capability,
)


class GuardianDispatcherState(str, Enum):
    READY = "READY"
    FENCED = "FENCED"
    RECOVERY_ONLY = "RECOVERY_ONLY"


@dataclass(frozen=True)
class DispatchSubmission:
    result: DispatchPrepareResult
    future: Future | None


class GuardianDispatcher:
    """Only NEW_PREPARED intents can enter the Owner Thread queue.

    The payload is passed as immutable bytes; its SHA-256 must match the signed
    ticket before the ledger transaction is attempted. Duplicate requests are
    query-only. Any uncertain commit or queue/owner failure fences this dispatcher.
    """

    def __init__(self, ledger: GuardianAuthorizationLedger, owner_thread: GuardianOwnerThread,
                 key_provider, session_authority: GuardianSessionAuthority):
        if not isinstance(ledger, GuardianAuthorizationLedger):
            raise TypeError("GuardianAuthorizationLedger required")
        if not isinstance(owner_thread, GuardianOwnerThread):
            raise TypeError("GuardianOwnerThread required")
        if not owner_thread.dispatch_only:
            raise ValueError("GuardianDispatcher requires dispatch_only Owner Thread")
        self._ledger = ledger
        self._owner_thread = owner_thread
        self._submit = _create_dispatcher_submit_capability(owner_thread)
        if not isinstance(session_authority, GuardianSessionAuthority):
            raise TypeError("GuardianSessionAuthority required")
        self._keys = key_provider
        self._session_authority = session_authority
        self._lock = threading.RLock()
        self._state = GuardianDispatcherState.READY

    @property
    def owner_thread(self) -> GuardianOwnerThread:
        """Exact OwnerThread instance used by this Dispatcher."""
        return self._owner_thread

    @property
    def state(self) -> GuardianDispatcherState:
        with self._lock:
            return self._state

    def _fence(self):
        with self._lock:
            self._state = GuardianDispatcherState.RECOVERY_ONLY

    def stop_accepting(self) -> None:
        """Irreversibly stop dispatch submissions for this composition instance."""
        self._fence()

    def dispatch(self, ticket: SignedAuthorizationTicket, session: EstablishedSessionContext,
                 payload: bytes) -> DispatchSubmission:
        if not isinstance(ticket, SignedAuthorizationTicket) or not isinstance(session, EstablishedSessionContext):
            raise AuthorizationError("signed ticket and Guardian-established session are required")
        if not isinstance(payload, bytes):
            raise AuthorizationError("dispatch payload must be immutable bytes")
        if hashlib.sha256(payload).hexdigest() != ticket.claims.payload_sha256:
            raise AuthorizationError("dispatch payload digest does not match signed ticket")
        # Keep session lifecycle locked from identity derivation through durable
        # intent preparation and OwnerThread queue admission. Connection close
        # therefore linearizes strictly before or after this complete window.
        with self._session_authority.dispatch_binding(session, ticket) as binding:
            with self._lock:
                if self._state is not GuardianDispatcherState.READY:
                    raise OwnerThreadError("dispatcher is fenced; only recovery/query operations are permitted")
                result = self._ledger.prepare_dispatch(ticket, binding, self._keys)
                if result is DispatchPrepareResult.COMMIT_UNCERTAIN:
                    self._state = GuardianDispatcherState.RECOVERY_ONLY
                    return DispatchSubmission(result, None)
                if result is DispatchPrepareResult.ALREADY_CONSUMED_QUERY_ONLY:
                    return DispatchSubmission(result, None)
                if result is not DispatchPrepareResult.NEW_PREPARED:
                    self._state = GuardianDispatcherState.RECOVERY_ONLY
                    return DispatchSubmission(DispatchPrepareResult.COMMIT_UNCERTAIN, None)
                intent = self._ledger.get_dispatch_intent(ticket.claims.request_id)
                if intent is None or intent[11] != "PREPARED":
                    self._state = GuardianDispatcherState.RECOVERY_ONLY
                    return DispatchSubmission(DispatchPrepareResult.COMMIT_UNCERTAIN, None)
                try:
                    future = self._submit.submit(
                        ticket.claims.request_id, ticket.claims.owner_generation,
                        intent[4], ticket.claims.handler_id, payload,
                    )
                except BaseException:
                    self._state = GuardianDispatcherState.RECOVERY_ONLY
                    raise
                def observe_completion(done):
                    if done.cancelled():
                        self._fence()
                        return
                    try:
                        done.exception()
                    except BaseException:
                        self._fence()
                    else:
                        if done.exception() is not None:
                            self._fence()
                future.add_done_callback(observe_completion)
                return DispatchSubmission(result, future)
