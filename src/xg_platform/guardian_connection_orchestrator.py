"""Offline-only Guardian connection lifecycle orchestration.

Composes existing peer capture, same-thread impersonation, mutual handshake,
and session authority contracts. It does not create/listen on a Win32 pipe and
must not be treated as a production IPC adapter.
"""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Iterable

from .guardian_authenticated_session import (
    EstablishedSessionContext, GuardianSessionAuthority, PeerIdentity,
)
from .guardian_handshake_contract import (
    GuardianGatewayHandshake, HandshakeIdentity, HandshakeMessage,
    HandshakeProof, HandshakeRole, HandshakeState, ReviewedHandshakeCrypto,
    DurableHandshakeReplayRegistry,
)
from .guardian_impersonation_contract import (
    AuthenticatedPipePeer, PipeClientImpersonationGuard, PipeImpersonationApi,
)
from .guardian_security_contract import (
    BoundPeerProcess, PipePeerIdentityApi, PipePeerRole, capture_pipe_peer,
)


class GuardianConnectionError(RuntimeError):
    """The offline connection lifecycle failed closed."""


@dataclass(frozen=True)
class OfflineConnectionResult:
    session: EstablishedSessionContext
    gateway_identity: HandshakeIdentity
    guardian_identity: HandshakeIdentity


class GuardianOfflineConnection:
    """One offline connection pinned to one pipe handle and generation."""

    def __init__(self, *, pipe_handle: int, connection_binding_id: str,
                 peer: BoundPeerProcess, authenticated_peer: AuthenticatedPipePeer,
                 guardian_identity: HandshakeIdentity, authority: GuardianSessionAuthority,
                 crypto: ReviewedHandshakeCrypto,
                 replay_registry: DurableHandshakeReplayRegistry,
                 supported_versions: tuple[tuple[int, int], ...],
                 minimum_version: tuple[int, int]):
        self._pipe_handle = pipe_handle
        self._connection_binding_id = connection_binding_id
        self._peer = peer
        self._authenticated_peer = authenticated_peer
        self._guardian_identity = guardian_identity
        self._authority = authority
        self._crypto = crypto
        self._replay_registry = replay_registry
        self._supported_versions = supported_versions
        self._minimum_version = minimum_version
        self._handshake: GuardianGatewayHandshake | None = None
        self._gateway_identity: HandshakeIdentity | None = None
        self._session_id: str | None = None
        self._connection_context = None
        self._session: EstablishedSessionContext | None = None
        self._closed = False
        self._authority_closed = False
        self._handshake_closed = False
        self._peer_closed = False
        self._thread_ident = threading.get_ident()
        self._lock = threading.RLock()

    @property
    def state(self) -> HandshakeState:
        if self._closed:
            return HandshakeState.CLOSED
        return HandshakeState.NEW if self._handshake is None else self._handshake.state

    @property
    def session(self) -> EstablishedSessionContext | None:
        return self._session

    def _assert_live(self) -> None:
        if threading.get_ident() != self._thread_ident:
            raise GuardianConnectionError("Guardian connection must remain on its dedicated IPC thread")
        if self._closed:
            raise GuardianConnectionError("connection is closed")
        try:
            self._peer.assert_live_for_pipe(self._pipe_handle)
        except Exception as exc:
            self.close()
            raise GuardianConnectionError("pipe peer or connection generation is no longer live") from exc

    def server_hello(self, gateway_hello: HandshakeMessage) -> HandshakeMessage:
        with self._lock:
            self._assert_live()
            if self._handshake is not None:
                raise GuardianConnectionError("Gateway hello was already processed")
            try:
                if not isinstance(gateway_hello, HandshakeMessage):
                    raise GuardianConnectionError("typed Gateway hello is required")
                if gateway_hello.role is not HandshakeRole.GATEWAY:
                    raise GuardianConnectionError("hello role is not Gateway")
                if gateway_hello.connection_binding_id != self._connection_binding_id:
                    raise GuardianConnectionError("hello is not bound to this Guardian pipe connection")
                process = self._authenticated_peer.process_identity
                claimed = gateway_hello.identity
                if (claimed.role is not HandshakeRole.GATEWAY
                        or claimed.service_sid != self._authenticated_peer.service_sid
                        or claimed.process_id != process.process_id
                        or claimed.creation_filetime != process.creation_filetime):
                    raise GuardianConnectionError("Gateway hello identity differs from OS-authenticated peer")
                self._gateway_identity = claimed
                self._session_id = gateway_hello.session_id
                self._handshake = GuardianGatewayHandshake(
                    self._guardian_identity, claimed, self._connection_binding_id,
                    self._supported_versions, self._minimum_version,
                    self._crypto, self._replay_registry,
                )
                return self._handshake.accept_gateway_hello(gateway_hello)
            except BaseException:
                self.close()
                raise

    def verify_gateway_proof_and_make_server_proof(self, proof: HandshakeProof) -> HandshakeProof:
        with self._lock:
            self._assert_live()
            try:
                if self._handshake is None:
                    raise GuardianConnectionError("Gateway hello has not been accepted")
                self._handshake.verify_client_proof(proof)
                return self._handshake.make_server_proof()
            except BaseException:
                self.close()
                raise

    def verify_gateway_finished_and_establish(self, proof: HandshakeProof) -> OfflineConnectionResult:
        with self._lock:
            self._assert_live()
            if self._session is not None:
                raise GuardianConnectionError("session already established")
            try:
                if self._handshake is None or self._session_id is None or self._gateway_identity is None:
                    raise GuardianConnectionError("handshake has not started")
                self._handshake.verify_client_finished(proof)
                if self._handshake.state is not HandshakeState.ESTABLISHED:
                    raise GuardianConnectionError("mutual handshake did not reach ESTABLISHED")
                process = self._authenticated_peer.process_identity
                context = self._authority.open_offline_connection(
                    peer_identity=PeerIdentity(
                        self._authenticated_peer.service_sid,
                        process.process_id, process.creation_filetime,
                    ),
                    connection_binding_id=self._connection_binding_id,
                )
                self._connection_context = context
                self._session = self._authority.establish_offline_session(
                    context, session_id=self._session_id,
                )
                return OfflineConnectionResult(
                    self._session, self._gateway_identity, self._guardian_identity,
                )
            except BaseException:
                self.close()
                raise

    def close(self) -> None:
        # G-11: per-step completion tracking. A failing step does not mark
        # the whole close done; retrying close() re-attempts only the
        # unconfirmed steps (session revocation included).
        with self._lock:
            if self._closed:
                return
            errors = []
            if self._connection_context is not None and not self._authority_closed:
                try:
                    self._authority.close_connection(self._connection_context)
                except BaseException as exc:
                    errors.append(exc)
                else:
                    self._authority_closed = True
            if self._handshake is not None and not self._handshake_closed:
                try:
                    self._handshake.close()
                except BaseException as exc:
                    errors.append(exc)
                else:
                    self._handshake_closed = True
            if not self._peer_closed:
                try:
                    self._peer.close()
                except BaseException as exc:
                    errors.append(exc)
                else:
                    self._peer_closed = True
            if errors:
                raise errors[0]
            self._closed = True


class GuardianOfflineConnectionOrchestrator:
    """Offline-only adapter; production Win32 listener remains a separate task."""

    def __init__(
        self, *, guardian_identity: HandshakeIdentity,
        expected_gateway_sid: str, expected_gateway_image_sha256: str,
        authority: GuardianSessionAuthority, peer_api: PipePeerIdentityApi,
        impersonation_guard: PipeClientImpersonationGuard,
        impersonation_api: PipeImpersonationApi,
        crypto: ReviewedHandshakeCrypto,
        replay_registry: DurableHandshakeReplayRegistry,
        supported_versions: Iterable[tuple[int, int]] = ((1, 0),),
        minimum_version: tuple[int, int] = (1, 0),
    ):
        if not isinstance(guardian_identity, HandshakeIdentity) or guardian_identity.role is not HandshakeRole.GUARDIAN:
            raise GuardianConnectionError("Guardian handshake identity is required")
        if not isinstance(authority, GuardianSessionAuthority):
            raise GuardianConnectionError("Guardian session authority is required")
        if not isinstance(impersonation_guard, PipeClientImpersonationGuard):
            raise GuardianConnectionError("same-thread impersonation guard is required")
        if not re.fullmatch(r"S-1-5-80-(?:[0-9]+-){4}[0-9]+", expected_gateway_sid or ""):
            raise GuardianConnectionError("pinned Gateway service SID is invalid")
        if not re.fullmatch(r"[0-9a-f]{64}", expected_gateway_image_sha256 or ""):
            raise GuardianConnectionError("pinned Gateway image digest is invalid")
        self._guardian_identity = guardian_identity
        self._expected_gateway_sid = expected_gateway_sid
        self._expected_gateway_image = expected_gateway_image_sha256
        self._authority = authority
        self._peer_api = peer_api
        self._impersonation_guard = impersonation_guard
        self._impersonation_api = impersonation_api
        self._crypto = crypto
        self._replay_registry = replay_registry
        self._versions = tuple(supported_versions)
        self._minimum_version = minimum_version

    def begin_offline_connection(
        self, *, pipe_handle: int, guardian_connection_binding_id: str,
    ) -> GuardianOfflineConnection:
        """Capture OS peer and perform short-lived impersonation/revert.

        The connection binding ID must come from the trusted Guardian accept path,
        never from a client DTO. No listener or production pipe is started here.
        """
        if not isinstance(guardian_connection_binding_id, str) or not re.fullmatch(
            r"[0-9a-f]{32}", guardian_connection_binding_id
        ):
            raise GuardianConnectionError("trusted Guardian connection binding is invalid")
        peer = capture_pipe_peer(
            pipe_handle, PipePeerRole.GATEWAY_CLIENT,
            self._expected_gateway_sid, self._expected_gateway_image, self._peer_api,
        )
        try:
            authenticated = self._impersonation_guard.authenticate_bound_gateway_peer(
                pipe_handle, peer, self._expected_gateway_sid, self._impersonation_api,
            )
            return GuardianOfflineConnection(
                pipe_handle=pipe_handle,
                connection_binding_id=guardian_connection_binding_id,
                peer=peer, authenticated_peer=authenticated,
                guardian_identity=self._guardian_identity,
                authority=self._authority, crypto=self._crypto,
                replay_registry=self._replay_registry,
                supported_versions=self._versions,
                minimum_version=self._minimum_version,
            )
        except BaseException:
            peer.close()
            raise




