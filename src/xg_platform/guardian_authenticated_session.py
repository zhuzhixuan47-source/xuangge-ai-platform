"""Guardian-private authenticated session context (offline adapter only).

This module models the trust boundary required by P0-E. It is NOT a Win32
Named Pipe implementation: production peer identity must come from the
Guardian-owned transport and OS impersonation/revert lifecycle.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from .guardian_authorization import (
    AuthorizationBinding,
    AuthorizationError,
    SignedAuthorizationTicket,
)
from .guardian_security_contract import validate_service_sid


class GuardianSessionError(AuthorizationError):
    """A connection/session is not trusted for dispatch."""


@dataclass(frozen=True)
class PeerIdentity:
    sid: str
    pid: int
    creation_filetime: int

    def __post_init__(self) -> None:
        try:
            validate_service_sid(self.sid)
        except Exception as exc:
            raise GuardianSessionError("peer SID is invalid") from exc
        if type(self.pid) is not int or self.pid <= 0:
            raise GuardianSessionError("peer PID is invalid")
        if type(self.creation_filetime) is not int or self.creation_filetime <= 0:
            raise GuardianSessionError("peer process creation time is invalid")


class AuthenticatedPeerContext:
    """Opaque connection capability; instances are minted by an authority."""

    __slots__ = ("_authority", "_seal", "_connection_id", "_peer")

    def __init__(self, authority, seal, connection_id: str, peer: PeerIdentity):
        if seal is not authority._seal:
            raise GuardianSessionError("peer context must be minted by Guardian")
        object.__setattr__(self, "_authority", authority)
        object.__setattr__(self, "_seal", seal)
        object.__setattr__(self, "_connection_id", connection_id)
        object.__setattr__(self, "_peer", peer)

    def __setattr__(self, name, value):
        raise GuardianSessionError("authenticated peer context is immutable")


class EstablishedSessionContext:
    """Opaque established-session capability bound to one live connection."""

    __slots__ = ("_authority", "_seal", "_connection", "_session_id")

    def __init__(self, authority, seal, connection: AuthenticatedPeerContext,
                 session_id: str):
        if seal is not authority._seal or connection._authority is not authority:
            raise GuardianSessionError("session context must be minted by Guardian")
        object.__setattr__(self, "_authority", authority)
        object.__setattr__(self, "_seal", seal)
        object.__setattr__(self, "_connection", connection)
        object.__setattr__(self, "_session_id", session_id)

    def __setattr__(self, name, value):
        raise GuardianSessionError("established session context is immutable")


class GuardianSessionAuthority:
    """Serializes session revocation against authorization + queue admission.

    The only connection/session minting methods here are explicitly offline
    adapters. A production implementation must replace their caller with the
    Guardian-owned Win32 transport, not expose them to IPC clients.
    """

    def __init__(self, *, guardian_identity: PeerIdentity,
                 guardian_instance_id: str, owner_generation: int):
        if not isinstance(guardian_identity, PeerIdentity):
            raise GuardianSessionError("trusted local Guardian identity required")
        if (not isinstance(guardian_instance_id, str) or len(guardian_instance_id) != 32
                or any(c not in "0123456789abcdef" for c in guardian_instance_id)):
            raise GuardianSessionError("Guardian instance ID is invalid")
        if type(owner_generation) is not int or owner_generation <= 0:
            raise GuardianSessionError("owner generation is invalid")
        self._guardian_identity = guardian_identity
        self._guardian_instance_id = guardian_instance_id
        self._owner_generation = owner_generation
        self._seal = object()
        self._lock = threading.RLock()
        self._connections: dict[str, dict] = {}
        self._used_session_ids: set[str] = set()

    def open_offline_connection(self, *, peer_identity: PeerIdentity,
                                connection_binding_id: str) -> AuthenticatedPeerContext:
        """Test-only stand-in for OS identity captured by Guardian Pipe server."""
        if not isinstance(peer_identity, PeerIdentity):
            raise GuardianSessionError("peer identity must be captured by trusted adapter")
        if (not isinstance(connection_binding_id, str) or len(connection_binding_id) != 32
                or any(c not in "0123456789abcdef" for c in connection_binding_id)):
            raise GuardianSessionError("connection binding ID is invalid")
        with self._lock:
            if connection_binding_id in self._connections:
                raise GuardianSessionError("connection binding ID was already used")
            context = AuthenticatedPeerContext(self, self._seal,
                                               connection_binding_id, peer_identity)
            self._connections[connection_binding_id] = {
                "context": context, "state": "OPEN", "session": None,
            }
            return context

    def establish_offline_session(self, connection: AuthenticatedPeerContext,
                                  *, session_id: str) -> EstablishedSessionContext:
        """Test-only stand-in for a successfully verified Guardian handshake."""
        if not isinstance(connection, AuthenticatedPeerContext):
            raise GuardianSessionError("authenticated peer context required")
        if (not isinstance(session_id, str) or len(session_id) != 32
                or any(c not in "0123456789abcdef" for c in session_id)):
            raise GuardianSessionError("session ID is invalid")
        with self._lock:
            record = self._record_for_connection(connection)
            if record["state"] != "OPEN" or record["session"] is not None:
                raise GuardianSessionError("connection cannot establish another session")
            if session_id in self._used_session_ids:
                raise GuardianSessionError("session ID replay detected")
            session = EstablishedSessionContext(self, self._seal, connection, session_id)
            self._used_session_ids.add(session_id)
            record["state"] = "ESTABLISHED"
            record["session"] = session
            return session

    def close_connection(self, connection: AuthenticatedPeerContext) -> None:
        with self._lock:
            record = self._record_for_connection(connection)
            record["state"] = "CLOSED"
            record["session"] = None

    def _record_for_connection(self, connection: AuthenticatedPeerContext) -> dict:
        if (not isinstance(connection, AuthenticatedPeerContext)
                or connection._authority is not self or connection._seal is not self._seal):
            raise GuardianSessionError("connection capability is not owned by this Guardian")
        record = self._connections.get(connection._connection_id)
        if record is None or record["context"] is not connection:
            raise GuardianSessionError("connection capability is unknown or replaced")
        return record

    @contextmanager
    def dispatch_binding(self, session: EstablishedSessionContext,
                         ticket: SignedAuthorizationTicket) -> Iterator[AuthorizationBinding]:
        """Hold the lifecycle lock through caller's ledger + queue admission."""
        if not isinstance(ticket, SignedAuthorizationTicket):
            raise GuardianSessionError("signed authorization ticket required")
        with self._lock:
            if (not isinstance(session, EstablishedSessionContext)
                    or session._authority is not self or session._seal is not self._seal):
                raise GuardianSessionError("established session capability is invalid")
            record = self._record_for_connection(session._connection)
            if record["state"] != "ESTABLISHED" or record["session"] is not session:
                raise GuardianSessionError("session is not established on a live connection")
            claims = ticket.claims
            peer = session._connection._peer
            local = self._guardian_identity
            if (peer.sid != claims.gateway_sid or peer.pid != claims.gateway_pid
                    or peer.creation_filetime != claims.gateway_creation_filetime):
                raise GuardianSessionError("ticket Gateway identity differs from authenticated peer")
            if (local.sid != claims.guardian_sid or local.pid != claims.guardian_pid
                    or local.creation_filetime != claims.guardian_creation_filetime):
                raise GuardianSessionError("ticket Guardian identity differs from local Guardian")
            if (self._guardian_instance_id != claims.guardian_instance_id
                    or self._owner_generation != claims.owner_generation):
                raise GuardianSessionError("ticket belongs to a stale Guardian instance or owner generation")
            if (session._session_id != claims.session_id
                    or session._connection._connection_id != claims.connection_binding_id):
                raise GuardianSessionError("ticket session/connection binding mismatch")
            values = {
                name: getattr(claims, name)
                for name in AuthorizationBinding.__dataclass_fields__
            }
            yield AuthorizationBinding(**values)
