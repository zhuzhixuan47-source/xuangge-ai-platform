"""Offline fail-closed contracts for pipe-client token capture and identity binding."""
from __future__ import annotations
import threading
from dataclasses import dataclass
from typing import Protocol, Iterable
from .guardian_security_contract import (
    TokenSidClaim, GuardianSecurityError, PipePeerRole, PeerProcessIdentity,
    BoundPeerProcess, validate_live_service_token,
)

class ImpersonationError(GuardianSecurityError):
    pass

class ImpersonationFatalError(BaseException):
    """Fatal control-flow failure: the Guardian process and IPC thread must not resume."""

class PipeImpersonationApi(Protocol):
    def impersonate_named_pipe_client(self, pipe_handle: int) -> bool: ...
    def get_thread_token_sid_claims(self) -> Iterable[TokenSidClaim]: ...
    def is_thread_token_restricted(self) -> bool: ...
    def revert_to_self(self) -> bool: ...

class ImpersonationThreadFence(Protocol):
    def fence_current_thread(self, reason_code: str) -> bool: ...

class GuardianProcessFence(Protocol):
    def fence_guardian_process(self, reason_code: str) -> bool: ...

@dataclass(frozen=True)
class ImpersonatedTokenSnapshot:
    claims: tuple[TokenSidClaim, ...]
    is_restricted: bool

@dataclass(frozen=True)
class AuthenticatedPipePeer:
    pipe_handle: int
    process_identity: PeerProcessIdentity
    service_sid: str
    token_claims: tuple[TokenSidClaim, ...]
    connection_generation: bytes

class PipeClientImpersonationGuard:
    """Short-lived impersonation on one IPC thread; no token escapes this contract."""
    __slots__ = ("_thread_ident", "_fenced", "_fence", "_process_fence")

    def __init__(self, fence: ImpersonationThreadFence, process_fence: GuardianProcessFence):
        if fence is None or not callable(getattr(fence, "fence_current_thread", None)):
            raise ImpersonationError("a thread-fence controller is required")
        if process_fence is None or not callable(getattr(process_fence, "fence_guardian_process", None)):
            raise ImpersonationError("a Guardian process-fence controller is required")
        object.__setattr__(self, "_thread_ident", threading.get_ident())
        object.__setattr__(self, "_fenced", False)
        object.__setattr__(self, "_fence", fence)
        object.__setattr__(self, "_process_fence", process_fence)

    def __setattr__(self, name, value):
        raise AttributeError("impersonation guard binding is immutable")

    def _assert_usable(self):
        if threading.get_ident() != self._thread_ident:
            raise ImpersonationError("impersonation guard used from a different thread")
        if self._fenced:
            raise ImpersonationFatalError("IPC thread is permanently fenced")

    def _fatal_revert_failure(self, cause: BaseException | None):
        object.__setattr__(self, "_fenced", True)
        process_ok = False
        thread_ok = False
        process_error = None
        thread_error = None
        try:
            process_ok = self._process_fence.fence_guardian_process("IMPERSONATION_REVERT_FAILED") is True
        except BaseException as exc:
            process_error = exc
        try:
            thread_ok = self._fence.fence_current_thread("IMPERSONATION_REVERT_FAILED") is True
        except BaseException as exc:
            thread_error = exc
        if not process_ok or not thread_ok:
            error = ImpersonationFatalError(
                "RevertToSelf failed and Guardian process/thread fencing was not confirmed"
            )
            error.__cause__ = process_error or thread_error or cause
            raise error
        error = ImpersonationFatalError(
            "RevertToSelf failed; durable Guardian FENCED and IPC-thread fence were requested"
        )
        error.__cause__ = cause
        raise error

    def capture_client_token_snapshot(
        self, pipe_handle: int, api: PipeImpersonationApi
    ) -> ImpersonatedTokenSnapshot:
        self._assert_usable()
        if isinstance(pipe_handle, bool) or not isinstance(pipe_handle, int) or pipe_handle <= 0:
            raise ImpersonationError("invalid connected pipe handle")
        if api is None:
            raise ImpersonationError("pipe impersonation API is required")
        claims = None
        restricted = None
        operation_error = None
        impersonation_succeeded = False
        try:
            result = api.impersonate_named_pipe_client(pipe_handle)
            if result is not True:
                raise ImpersonationError("ImpersonateNamedPipeClient failed or returned an ambiguous result")
            impersonation_succeeded = True
            claims = tuple(api.get_thread_token_sid_claims())
            restricted = api.is_thread_token_restricted()
            if not isinstance(restricted, bool):
                raise ImpersonationError("thread token restricted-state query is ambiguous")
        except BaseException as exc:
            operation_error = exc
        # Always attempt RevertToSelf, including failed impersonation and BaseException paths.
        try:
            reverted = api.revert_to_self()
        except BaseException as exc:
            self._fatal_revert_failure(operation_error or exc)
        if reverted is not True:
            self._fatal_revert_failure(operation_error)
        if operation_error is not None:
            if isinstance(operation_error, ImpersonationError):
                raise operation_error
            # Preserve process-control exceptions after RevertToSelf has succeeded.
            # Ordinary adapter/runtime errors are normalized to the contract error.
            if not isinstance(operation_error, Exception):
                raise operation_error
            raise ImpersonationError("pipe client token capture failed") from operation_error
        if not impersonation_succeeded or claims is None or restricted is None:
            raise ImpersonationError("pipe client token snapshot is incomplete")
        return ImpersonatedTokenSnapshot(claims=claims, is_restricted=restricted)

    def capture_client_claims(self, pipe_handle: int, api: PipeImpersonationApi) -> tuple[TokenSidClaim, ...]:
        """Capture token claims only; this result MUST NOT authenticate a peer.

        Authorization callers must use authenticate_bound_gateway_peer(), which
        requires the same live pipe-bound process identity and connection generation.
        """
        snapshot = self.capture_client_token_snapshot(pipe_handle, api)
        if snapshot.is_restricted:
            raise ImpersonationError("restricted impersonation token is not accepted")
        return snapshot.claims

    def authenticate_bound_gateway_peer(
        self, pipe_handle: int, peer: BoundPeerProcess,
        expected_gateway_sid: str, api: PipeImpersonationApi,
    ) -> AuthenticatedPipePeer:
        self._assert_usable()
        if not isinstance(peer, BoundPeerProcess):
            raise ImpersonationError("a live process identity binding is required")
        try:
            peer.assert_live_for_pipe(pipe_handle)
        except GuardianSecurityError as exc:
            raise ImpersonationError("process identity binding is closed or no longer belongs to this live connection") from exc
        identity = peer.identity
        if identity.role is not PipePeerRole.GATEWAY_CLIENT:
            raise ImpersonationError("pipe peer role is not Gateway client")
        if identity.service_sid != expected_gateway_sid:
            raise ImpersonationError("process-handle service SID does not match configured Gateway SID")
        snapshot = self.capture_client_token_snapshot(pipe_handle, api)
        if snapshot.is_restricted:
            raise ImpersonationError("restricted impersonation token is not accepted")
        validate_live_service_token(snapshot.claims, expected_gateway_sid)
        # Re-check after impersonation/revert: disconnect or numeric handle reuse during
        # token capture invalidates the entire authentication result.
        try:
            peer.assert_live_for_pipe(pipe_handle)
        except GuardianSecurityError as exc:
            raise ImpersonationError("pipe connection changed during peer authentication") from exc
        return AuthenticatedPipePeer(
            pipe_handle=pipe_handle, process_identity=identity,
            service_sid=expected_gateway_sid, token_claims=snapshot.claims,
            connection_generation=peer.connection_generation,
        )

