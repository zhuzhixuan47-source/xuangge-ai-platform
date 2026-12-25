"""Offline transcript-bound Guardian/Gateway handshake state machine.

No cryptographic algorithm is implemented here. Production must inject a reviewed
proof provider and a durable atomic replay registry.
"""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, Iterable

from .guardian_security_contract import GuardianSecurityError, validate_service_sid
from .guardian_ipc_contract import negotiate_protocol


_ID = re.compile(r"^[0-9a-f]{32}$")
_CHALLENGE = re.compile(r"^[0-9a-f]{64}$")
_MAX_PROOF_BYTES = 2048


class HandshakeError(GuardianSecurityError):
    pass


class HandshakeRole(str, Enum):
    GUARDIAN = "GUARDIAN"
    GATEWAY = "GATEWAY"


class HandshakeState(str, Enum):
    NEW = "NEW"
    HELLO_SENT = "HELLO_SENT"
    CLIENT_HELLO_ACCEPTED = "CLIENT_HELLO_ACCEPTED"
    SERVER_HELLO_ACCEPTED = "SERVER_HELLO_ACCEPTED"
    CLIENT_PROOF_SENT = "CLIENT_PROOF_SENT"
    CLIENT_AUTHENTICATED = "CLIENT_AUTHENTICATED"
    SERVER_PROOF_SENT = "SERVER_PROOF_SENT"
    SERVER_AUTHENTICATED = "SERVER_AUTHENTICATED"
    ESTABLISHED = "ESTABLISHED"
    FAILED = "FAILED"
    CLOSED = "CLOSED"


class ProofStage(str, Enum):
    CLIENT_AUTH = "CLIENT_AUTH"
    SERVER_AUTH = "SERVER_AUTH"
    CLIENT_FINISHED = "CLIENT_FINISHED"


@dataclass(frozen=True)
class HandshakeIdentity:
    role: HandshakeRole
    service_sid: str
    process_id: int
    creation_filetime: int
    service_instance_id: str

    def __post_init__(self):
        if not isinstance(self.role, HandshakeRole):
            raise HandshakeError("invalid handshake identity role")
        validate_service_sid(self.service_sid)
        for value in (self.process_id, self.creation_filetime):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise HandshakeError("invalid handshake process identity")
        if not isinstance(self.service_instance_id, str) or not _ID.fullmatch(self.service_instance_id):
            raise HandshakeError("invalid service instance identifier")


@dataclass(frozen=True)
class HandshakeMessage:
    role: HandshakeRole
    identity: HandshakeIdentity
    session_id: str
    connection_binding_id: str
    supported_versions: tuple[tuple[int, int], ...]
    challenge: str
    selected_version: tuple[int, int] | None = None

    def __post_init__(self):
        if not isinstance(self.role, HandshakeRole) or self.identity.role is not self.role:
            raise HandshakeError("handshake message role/identity mismatch")
        if not isinstance(self.session_id, str) or not _ID.fullmatch(self.session_id):
            raise HandshakeError("invalid handshake session ID")
        if not isinstance(self.connection_binding_id, str) or not _ID.fullmatch(self.connection_binding_id):
            raise HandshakeError("invalid connection binding ID")
        if not isinstance(self.challenge, str) or not _CHALLENGE.fullmatch(self.challenge):
            raise HandshakeError("challenge must contain 256 random bits")
        if not isinstance(self.supported_versions, tuple) or not self.supported_versions:
            raise HandshakeError("supported version list is empty or invalid")
        if len(set(self.supported_versions)) != len(self.supported_versions):
            raise HandshakeError("duplicate protocol version")
        for version in self.supported_versions:
            if (not isinstance(version, tuple) or len(version) != 2
                    or type(version[0]) is not int or version[0] < 1
                    or type(version[1]) is not int or version[1] < 0):
                raise HandshakeError("invalid protocol version")
        if self.selected_version is not None:
            if (not isinstance(self.selected_version, tuple) or len(self.selected_version) != 2
                    or type(self.selected_version[0]) is not int or self.selected_version[0] < 1
                    or type(self.selected_version[1]) is not int or self.selected_version[1] < 0):
                raise HandshakeError("invalid selected protocol version")


@dataclass(frozen=True)
class HandshakeProof:
    role: HandshakeRole
    stage: ProofStage
    proof: bytes

    def __post_init__(self):
        if not isinstance(self.role, HandshakeRole) or not isinstance(self.stage, ProofStage):
            raise HandshakeError("invalid proof role or stage")
        if not isinstance(self.proof, bytes) or not (1 <= len(self.proof) <= _MAX_PROOF_BYTES):
            raise HandshakeError("proof is empty or exceeds maximum length")


class ReviewedHandshakeCrypto(Protocol):
    """Production adapter for a reviewed mutual-authentication proof construction."""
    def create_proof(self, transcript: bytes, role: HandshakeRole, stage: ProofStage) -> bytes: ...
    def verify_proof(self, transcript: bytes, role: HandshakeRole, stage: ProofStage, proof: bytes) -> bool: ...


class DurableHandshakeReplayRegistry(Protocol):
    """Guardian-side atomic durable consume; True only for first successful consumption."""
    def consume_once(self, session_id: str, client_challenge: str,
                     server_challenge: str, connection_binding_id: str) -> bool: ...


def _identity_wire(identity: HandshakeIdentity) -> dict:
    return {
        "role": identity.role.value,
        "service_sid": identity.service_sid,
        "process_id": identity.process_id,
        "creation_filetime": identity.creation_filetime,
        "service_instance_id": identity.service_instance_id,
    }


def build_handshake_transcript(client: HandshakeMessage, server: HandshakeMessage,
                               selected_version: tuple[int, int]) -> bytes:
    if client.role is not HandshakeRole.GATEWAY or server.role is not HandshakeRole.GUARDIAN:
        raise HandshakeError("transcript roles are not Gateway-client / Guardian-server")
    if client.session_id != server.session_id or client.connection_binding_id != server.connection_binding_id:
        raise HandshakeError("transcript messages belong to different sessions or pipe connections")
    highest = negotiate_protocol(client.supported_versions, server.supported_versions)
    if selected_version != highest or server.selected_version != highest:
        raise HandshakeError("protocol downgrade or non-highest version selection detected")
    value = {
        "protocol": {"client_offers": client.supported_versions,
                     "server_offers": server.supported_versions,
                     "selected": selected_version},
        "session_id": client.session_id,
        "connection_binding_id": client.connection_binding_id,
        "client": {"identity": _identity_wire(client.identity), "challenge": client.challenge},
        "server": {"identity": _identity_wire(server.identity), "challenge": server.challenge},
    }
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


class GuardianGatewayHandshake:
    """Gateway initiates; Guardian responds. One object is one pipe connection."""
    __slots__ = (
        "local_identity", "expected_peer", "connection_binding_id", "supported_versions",
        "minimum_version", "crypto", "replay_registry", "state", "_session_id",
        "_local_challenge", "_peer_hello", "_local_hello", "_transcript",
        "_client_proof_verified",
    )

    def __init__(self, local_identity: HandshakeIdentity, expected_peer: HandshakeIdentity,
                 connection_binding_id: str, supported_versions: Iterable[tuple[int, int]],
                 minimum_version: tuple[int, int], crypto: ReviewedHandshakeCrypto,
                 replay_registry: DurableHandshakeReplayRegistry | None = None):
        if not isinstance(local_identity, HandshakeIdentity) or not isinstance(expected_peer, HandshakeIdentity):
            raise HandshakeError("verified local and peer identities are required")
        if local_identity.role is expected_peer.role:
            raise HandshakeError("Guardian and Gateway roles must be opposite")
        if not isinstance(connection_binding_id, str) or not _ID.fullmatch(connection_binding_id):
            raise HandshakeError("invalid pipe connection binding")
        try:
            supplied_versions = tuple(supported_versions)
        except (TypeError, ValueError) as exc:
            raise HandshakeError("supported protocol versions are not iterable") from exc
        if not supplied_versions:
            raise HandshakeError("no supported protocol versions")
        for version in supplied_versions:
            if (not isinstance(version, tuple) or len(version) != 2
                    or type(version[0]) is not int or version[0] < 1
                    or type(version[1]) is not int or version[1] < 0):
                raise HandshakeError("invalid supported protocol version")
        if len(set(supplied_versions)) != len(supplied_versions):
            raise HandshakeError("duplicate supported protocol version")
        versions = tuple(sorted(supplied_versions))
        if (not isinstance(minimum_version, tuple) or len(minimum_version) != 2
                or type(minimum_version[0]) is not int or minimum_version[0] < 1
                or type(minimum_version[1]) is not int or minimum_version[1] < 0):
            raise HandshakeError("invalid minimum protocol version")
        if crypto is None or not callable(getattr(crypto, "create_proof", None)) or not callable(getattr(crypto, "verify_proof", None)):
            raise HandshakeError("reviewed handshake proof provider is required")
        if local_identity.role is HandshakeRole.GUARDIAN and (
            replay_registry is None or not callable(getattr(replay_registry, "consume_once", None))
        ):
            raise HandshakeError("Guardian requires a durable replay registry")
        self.local_identity = local_identity
        self.expected_peer = expected_peer
        self.connection_binding_id = connection_binding_id
        self.supported_versions = versions
        self.minimum_version = minimum_version
        self.crypto = crypto
        self.replay_registry = replay_registry
        self.state = HandshakeState.NEW
        self._session_id = None
        self._local_challenge = None
        self._peer_hello = None
        self._local_hello = None
        self._transcript = None
        self._client_proof_verified = False

    def _require_role(self, role: HandshakeRole):
        if self.local_identity.role is not role:
            raise HandshakeError("operation is not valid for this handshake role")

    def _fail(self, message: str):
        self.state = HandshakeState.FAILED
        raise HandshakeError(message)

    def begin_gateway(self) -> HandshakeMessage:
        self._require_role(HandshakeRole.GATEWAY)
        if self.state is not HandshakeState.NEW:
            self._fail("Gateway hello may be sent only once")
        self._session_id = secrets.token_hex(16)
        self._local_challenge = secrets.token_hex(32)
        message = HandshakeMessage(
            HandshakeRole.GATEWAY, self.local_identity, self._session_id,
            self.connection_binding_id, self.supported_versions, self._local_challenge,
        )
        self._local_hello = message
        self.state = HandshakeState.HELLO_SENT
        return message

    def accept_gateway_hello(self, client: HandshakeMessage) -> HandshakeMessage:
        self._require_role(HandshakeRole.GUARDIAN)
        if self.state is not HandshakeState.NEW:
            self._fail("Gateway hello may be accepted only once")
        if client.role is not HandshakeRole.GATEWAY or client.identity != self.expected_peer:
            self._fail("Gateway OS-authenticated identity mismatch")
        if client.connection_binding_id != self.connection_binding_id:
            self._fail("Gateway hello belongs to a different pipe connection")
        try:
            selected = negotiate_protocol(self.supported_versions, client.supported_versions)
        except Exception as exc:
            self.state = HandshakeState.FAILED
            raise HandshakeError("no mutually supported protocol version") from exc
        if selected < self.minimum_version:
            self._fail("negotiated protocol is below the pinned minimum")
        self._peer_hello = client
        self._session_id = client.session_id
        self._local_challenge = secrets.token_hex(32)
        server = HandshakeMessage(
            HandshakeRole.GUARDIAN, self.local_identity, self._session_id,
            self.connection_binding_id, self.supported_versions,
            self._local_challenge, selected,
        )
        self._local_hello = server
        self._transcript = build_handshake_transcript(client, server, selected)
        self.state = HandshakeState.CLIENT_HELLO_ACCEPTED
        return server

    def accept_guardian_hello(self, server: HandshakeMessage) -> None:
        self._require_role(HandshakeRole.GATEWAY)
        if self.state is not HandshakeState.HELLO_SENT:
            self._fail("Guardian hello arrived in an invalid state")
        client = self._local_hello
        if server.role is not HandshakeRole.GUARDIAN or server.identity != self.expected_peer:
            self._fail("Guardian OS-authenticated identity mismatch")
        if server.session_id != self._session_id or server.connection_binding_id != self.connection_binding_id:
            self._fail("Guardian hello belongs to a different session or pipe connection")
        try:
            selected = negotiate_protocol(client.supported_versions, server.supported_versions)
            if selected < self.minimum_version or server.selected_version != selected:
                self._fail("protocol downgrade or unsupported version selection")
            self._transcript = build_handshake_transcript(client, server, selected)
        except HandshakeError:
            raise
        except Exception as exc:
            self.state = HandshakeState.FAILED
            raise HandshakeError("Guardian protocol negotiation failed") from exc
        self._peer_hello = server
        self.state = HandshakeState.SERVER_HELLO_ACCEPTED

    def _proof(self, role: HandshakeRole, stage: ProofStage) -> HandshakeProof:
        try:
            raw = self.crypto.create_proof(self._transcript, role, stage)
            return HandshakeProof(role, stage, raw)
        except HandshakeError:
            self.state = HandshakeState.FAILED
            raise
        except BaseException as exc:
            self.state = HandshakeState.FAILED
            raise HandshakeError("handshake proof creation failed") from exc

    def _verify(self, proof: HandshakeProof, role: HandshakeRole, stage: ProofStage) -> bool:
        if not isinstance(proof, HandshakeProof) or proof.role is not role or proof.stage is not stage:
            self._fail("handshake proof role or stage mismatch")
        try:
            result = self.crypto.verify_proof(self._transcript, role, stage, proof.proof)
        except BaseException as exc:
            self.state = HandshakeState.FAILED
            raise HandshakeError("handshake proof verification failed") from exc
        if result is not True:
            self._fail("handshake proof is invalid")
        return True

    def make_client_proof(self) -> HandshakeProof:
        self._require_role(HandshakeRole.GATEWAY)
        if self.state is not HandshakeState.SERVER_HELLO_ACCEPTED:
            self._fail("Gateway client proof requested in invalid state")
        proof = self._proof(HandshakeRole.GATEWAY, ProofStage.CLIENT_AUTH)
        self.state = HandshakeState.CLIENT_PROOF_SENT
        return proof

    def verify_client_proof(self, proof: HandshakeProof) -> None:
        self._require_role(HandshakeRole.GUARDIAN)
        if self.state is not HandshakeState.CLIENT_HELLO_ACCEPTED:
            self._fail("Gateway client proof arrived in invalid state")
        self._verify(proof, HandshakeRole.GATEWAY, ProofStage.CLIENT_AUTH)
        client, server = self._peer_hello, self._local_hello
        try:
            consumed = self.replay_registry.consume_once(
                self._session_id, client.challenge, server.challenge, self.connection_binding_id
            )
        except BaseException as exc:
            self.state = HandshakeState.FAILED
            raise HandshakeError("durable handshake replay consumption failed") from exc
        if consumed is not True:
            self._fail("handshake session/challenge replay detected or durable consume unknown")
        self._client_proof_verified = True
        self.state = HandshakeState.CLIENT_AUTHENTICATED

    def make_server_proof(self) -> HandshakeProof:
        self._require_role(HandshakeRole.GUARDIAN)
        if self.state is not HandshakeState.CLIENT_AUTHENTICATED or not self._client_proof_verified:
            self._fail("Guardian server proof requested before Gateway authentication")
        proof = self._proof(HandshakeRole.GUARDIAN, ProofStage.SERVER_AUTH)
        self.state = HandshakeState.SERVER_PROOF_SENT
        return proof

    def verify_server_proof(self, proof: HandshakeProof) -> None:
        self._require_role(HandshakeRole.GATEWAY)
        if self.state is not HandshakeState.CLIENT_PROOF_SENT:
            self._fail("Guardian server proof arrived in invalid state")
        self._verify(proof, HandshakeRole.GUARDIAN, ProofStage.SERVER_AUTH)
        self.state = HandshakeState.SERVER_AUTHENTICATED

    def make_client_finished(self) -> HandshakeProof:
        self._require_role(HandshakeRole.GATEWAY)
        if self.state is not HandshakeState.SERVER_AUTHENTICATED:
            self._fail("Gateway Finished requested before Guardian authentication")
        proof = self._proof(HandshakeRole.GATEWAY, ProofStage.CLIENT_FINISHED)
        self.state = HandshakeState.ESTABLISHED
        return proof

    def verify_client_finished(self, proof: HandshakeProof) -> None:
        self._require_role(HandshakeRole.GUARDIAN)
        if self.state is not HandshakeState.SERVER_PROOF_SENT:
            self._fail("Gateway Finished arrived in invalid state")
        self._verify(proof, HandshakeRole.GATEWAY, ProofStage.CLIENT_FINISHED)
        self.state = HandshakeState.ESTABLISHED

    def close(self):
        self.state = HandshakeState.CLOSED
        self._transcript = None
        self._peer_hello = None
        self._local_hello = None

