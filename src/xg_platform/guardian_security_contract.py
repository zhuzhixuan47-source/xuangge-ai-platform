"""Pure offline contracts for Guardian service and pipe peer identity."""
from __future__ import annotations
import re
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, Iterable

SYSTEM_SID = "S-1-5-18"
SERVICE_SID_TYPE_UNRESTRICTED = 1
GUARDIAN_SERVICE_NAME = "XGPlatformGuardian"
GATEWAY_SERVICE_NAME = "XGPlatformGateway"
GUARDIAN_SERVICE_ACCOUNT = rf"NT SERVICE\{GUARDIAN_SERVICE_NAME}"
GATEWAY_SERVICE_ACCOUNT = rf"NT SERVICE\{GATEWAY_SERVICE_NAME}"
GUARDIAN_PIPE_NAME = r"\\.\pipe\XGPlatformGuardian.v1"
_SID = re.compile(r"^S-1-5-80-(?:[0-9]+-){4}[0-9]+$")
_HASH = re.compile(r"^[0-9a-f]{64}$")


class GuardianSecurityError(RuntimeError): pass
class PipePeerRole(str, Enum):
    GUARDIAN_SERVER = "guardian_server"
    GATEWAY_CLIENT = "gateway_client"


def validate_service_sid(value: str) -> str:
    if not isinstance(value, str) or not _SID.fullmatch(value):
        raise GuardianSecurityError("invalid Windows service SID")
    return value


@dataclass(frozen=True)
class ServiceIdentitySpec:
    service_name: str
    account_name: str
    service_sid_type: int = SERVICE_SID_TYPE_UNRESTRICTED
    def __post_init__(self):
        expected = {GUARDIAN_SERVICE_NAME: GUARDIAN_SERVICE_ACCOUNT,
                    GATEWAY_SERVICE_NAME: GATEWAY_SERVICE_ACCOUNT}
        if expected.get(self.service_name) != self.account_name:
            raise GuardianSecurityError("service name/account pairing is not pinned")
        if self.service_sid_type != SERVICE_SID_TYPE_UNRESTRICTED:
            raise GuardianSecurityError("service SID must be enabled as unrestricted")


GUARDIAN_IDENTITY_SPEC = ServiceIdentitySpec(GUARDIAN_SERVICE_NAME, GUARDIAN_SERVICE_ACCOUNT)
GATEWAY_IDENTITY_SPEC = ServiceIdentitySpec(GATEWAY_SERVICE_NAME, GATEWAY_SERVICE_ACCOUNT)


def build_guardian_pipe_sddl(guardian_sid: str, gateway_sid: str) -> str:
    guardian, gateway = validate_service_sid(guardian_sid), validate_service_sid(gateway_sid)
    if guardian == gateway:
        raise GuardianSecurityError("Guardian and Gateway service SIDs must differ")
    return f"D:P(A;;GA;;;SY)(A;;GA;;;{guardian})(A;;GRGW;;;{gateway})"


@dataclass(frozen=True)
class TokenSidClaim:
    sid: str
    enabled: bool
    deny_only: bool = False
    restricted: bool = False
    def __post_init__(self):
        validate_service_sid(self.sid)
        if not isinstance(self.enabled, bool) or not isinstance(self.deny_only, bool) or not isinstance(self.restricted, bool):
            raise GuardianSecurityError("token SID claim flags must be booleans")


def validate_live_service_token(claims: Iterable[TokenSidClaim], expected_sid: str) -> None:
    expected = validate_service_sid(expected_sid)
    try: snapshot = tuple(claims)
    except TypeError as exc: raise GuardianSecurityError("invalid token snapshot") from exc
    if not snapshot or not all(isinstance(x, TokenSidClaim) for x in snapshot):
        raise GuardianSecurityError("empty or malformed token snapshot")
    matches = [x for x in snapshot if x.sid == expected]
    if len(matches) != 1 or not matches[0].enabled or matches[0].deny_only or matches[0].restricted:
        raise GuardianSecurityError("required service SID is absent, ambiguous, disabled or deny-only")


@dataclass(frozen=True)
class PeerProcessIdentity:
    role: PipePeerRole
    process_id: int
    creation_filetime: int
    service_sid: str
    image_identity_sha256: str
    def __post_init__(self):
        if not isinstance(self.role, PipePeerRole): raise GuardianSecurityError("invalid peer role")
        for value in (self.process_id, self.creation_filetime):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise GuardianSecurityError("invalid PID or process creation FILETIME")
        validate_service_sid(self.service_sid)
        if not isinstance(self.image_identity_sha256, str) or not _HASH.fullmatch(self.image_identity_sha256):
            raise GuardianSecurityError("invalid pinned image digest")


class PipePeerIdentityApi(Protocol):
    def is_pipe_connected(self, pipe_handle: int) -> bool: ...
    def get_pipe_connection_generation(self, pipe_handle: int) -> bytes: ...
    def get_peer_pid(self, pipe_handle: int, role: PipePeerRole) -> int: ...
    def open_process(self, process_id: int) -> object: ...
    def get_process_id(self, process_handle: object) -> int: ...
    def get_creation_filetime(self, process_handle: object) -> int: ...
    def get_token_sid_claims(self, process_handle: object) -> Iterable[TokenSidClaim]: ...
    def is_token_restricted(self, process_handle: object) -> bool: ...
    def get_image_identity_sha256(self, process_handle: object) -> str: ...
    def is_process_alive(self, process_handle: object) -> bool: ...
    def close_process(self, process_handle: object) -> None: ...


class BoundPeerProcess:
    __slots__ = ("identity", "pipe_handle", "connection_generation", "_api", "_handle", "_closed", "_lock")
    def __init__(self, identity, pipe_handle, api, handle, connection_generation):
        if not isinstance(connection_generation, bytes) or not (16 <= len(connection_generation) <= 64):
            raise GuardianSecurityError("invalid pipe connection generation")
        object.__setattr__(self, "identity", identity)
        object.__setattr__(self, "pipe_handle", pipe_handle)
        object.__setattr__(self, "connection_generation", connection_generation)
        object.__setattr__(self, "_api", api)
        object.__setattr__(self, "_handle", handle)
        object.__setattr__(self, "_closed", False)
        object.__setattr__(self, "_lock", threading.RLock())

    def assert_live_for_pipe(self, pipe_handle):
        with self._lock:
            if self._closed:
                raise GuardianSecurityError("peer binding is closed")
            if pipe_handle != self.pipe_handle:
                raise GuardianSecurityError("peer binding belongs to a different pipe handle")
            try:
                connected = self._api.is_pipe_connected(pipe_handle)
                generation = self._api.get_pipe_connection_generation(pipe_handle)
                alive = self._api.is_process_alive(self._handle)
            except Exception as exc:
                raise GuardianSecurityError("pipe/process liveness is unknown") from exc
            if connected is not True or alive is not True:
                raise GuardianSecurityError("pipe connection or peer process is no longer live")
            if not isinstance(generation, bytes) or generation != self.connection_generation:
                raise GuardianSecurityError("pipe handle was disconnected or reused for another connection")
            return True

    def close(self):
        with self._lock:
            if self._closed:
                return
            object.__setattr__(self, "_closed", True)
            try:
                self._api.close_process(self._handle)
            except Exception as exc:
                raise GuardianSecurityError("peer handle close outcome unknown") from exc

    def __setattr__(self, name, value):
        raise AttributeError("bound peer process fields are immutable")
    def __enter__(self):
        self.assert_live_for_pipe(self.pipe_handle)
        return self
    def __exit__(self, exc_type, exc, tb):
        self.close()


def capture_pipe_peer(pipe_handle: int, role: PipePeerRole, expected_sid: str,
                      expected_image_sha256: str, api: PipePeerIdentityApi) -> BoundPeerProcess:
    if isinstance(pipe_handle, bool) or not isinstance(pipe_handle, int) or pipe_handle <= 0:
        raise GuardianSecurityError("invalid pipe handle")
    if not isinstance(role, PipePeerRole): raise GuardianSecurityError("invalid peer role")
    expected_sid = validate_service_sid(expected_sid)
    if not isinstance(expected_image_sha256, str) or not _HASH.fullmatch(expected_image_sha256):
        raise GuardianSecurityError("invalid expected image digest")
    handle = None
    try:
        if api.is_pipe_connected(pipe_handle) is not True:
            raise GuardianSecurityError("pipe connection is not live")
        generation = api.get_pipe_connection_generation(pipe_handle)
        if not isinstance(generation, bytes) or not (16 <= len(generation) <= 64):
            raise GuardianSecurityError("invalid pipe connection generation")
        pid = api.get_peer_pid(pipe_handle, role)
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise GuardianSecurityError("invalid PID returned by connected pipe")
        handle = api.open_process(pid)
        if handle is None or api.get_process_id(handle) != pid:
            raise GuardianSecurityError("process handle PID mismatch")
        if not api.is_process_alive(handle): raise GuardianSecurityError("peer process is not alive")
        creation = api.get_creation_filetime(handle)
        validate_live_service_token(api.get_token_sid_claims(handle), expected_sid)
        restricted = api.is_token_restricted(handle)
        if not isinstance(restricted, bool) or restricted:
            raise GuardianSecurityError("peer process token is restricted or restriction state is unknown")
        image = api.get_image_identity_sha256(handle)
        if image != expected_image_sha256: raise GuardianSecurityError("peer image identity mismatch")
        if not api.is_process_alive(handle): raise GuardianSecurityError("peer exited during identity capture")
        if api.is_pipe_connected(pipe_handle) is not True or api.get_pipe_connection_generation(pipe_handle) != generation:
            raise GuardianSecurityError("pipe disconnected or was reused during identity capture")
        result = BoundPeerProcess(PeerProcessIdentity(role, pid, creation, expected_sid, image), pipe_handle, api, handle, generation)
        handle = None
        return result
    except GuardianSecurityError:
        if handle is not None:
            try: api.close_process(handle)
            except Exception: pass
        raise
    except Exception as exc:
        if handle is not None:
            try: api.close_process(handle)
            except Exception: pass
        raise GuardianSecurityError("peer identity capture failed closed") from exc


def assert_peer_identity_matches(actual: PeerProcessIdentity, expected: PeerProcessIdentity) -> None:
    if not isinstance(actual, PeerProcessIdentity) or not isinstance(expected, PeerProcessIdentity) or actual != expected:
        raise GuardianSecurityError("peer identity changed within connection")





