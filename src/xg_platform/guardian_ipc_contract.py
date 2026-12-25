"""Strict data-only Guardian IPC DTOs. No transport, Win32 API or key custody lives here."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable

PROTOCOL_MAJOR = 2
PROTOCOL_MINOR = 0
MAX_MESSAGE_BYTES = 64 * 1024
MAX_PAYLOAD_BYTES = 32 * 1024
MAX_TICKET_CHARS = 4096
MAX_REQUEST_LIFETIME_MS = 5 * 60 * 1000
_MAX_JSON_DEPTH = 8
_MAX_JSON_NODES = 1024
_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_FORBIDDEN_KEYS = frozenset({
    "handle", "native_handle", "handle_value", "raw_handle", "process_handle",
    "thread_handle", "job_handle", "pipe_handle", "event_handle",
    "overlapped_handle", "overlapped_pointer", "pointer", "ptr", "handle_ptr",
})


class GuardianIpcContractError(ValueError):
    """Invalid or unsafe Guardian IPC data."""


class GuardianOperation(str, Enum):
    CREATE_REQUEST = "CREATE_REQUEST"
    QUERY_REQUEST = "QUERY_REQUEST"
    COMPLETE_REQUEST = "COMPLETE_REQUEST"


class GuardianResultCode(str, Enum):
    OK = "OK"
    INVALID_MESSAGE = "INVALID_MESSAGE"
    AUTH_FAILED = "AUTH_FAILED"
    IDENTITY_MISMATCH = "IDENTITY_MISMATCH"
    VERSION_UNSUPPORTED = "VERSION_UNSUPPORTED"
    TICKET_EXPIRED = "TICKET_EXPIRED"
    REPLAY_DETECTED = "REPLAY_DETECTED"
    CAPABILITY_DENIED = "CAPABILITY_DENIED"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    RECOVERY_ONLY = "RECOVERY_ONLY"
    REQUEST_NOT_FOUND = "REQUEST_NOT_FOUND"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    RESOURCE_STATE_UNKNOWN = "RESOURCE_STATE_UNKNOWN"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class GuardianRequestStatus(str, Enum):
    PREPARED = "PREPARED"
    CONTAINED = "CONTAINED"
    AUTHORIZED = "AUTHORIZED"
    STARTED = "STARTED"
    COMPLETING = "COMPLETING"
    ABORTING = "ABORTING"
    TERMINATION_CONFIRMED = "TERMINATION_CONFIRMED"
    RESOURCES_CLOSED = "RESOURCES_CLOSED"
    CLOSED = "CLOSED"
    UNKNOWN_QUARANTINED = "UNKNOWN_QUARANTINED"


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise GuardianIpcContractError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_constant(_: str) -> None:
    raise GuardianIpcContractError("non-standard JSON constant")


def _loads(raw: str | bytes) -> dict[str, Any]:
    if isinstance(raw, bytes):
        if len(raw) > MAX_MESSAGE_BYTES:
            raise GuardianIpcContractError("IPC message exceeds maximum size")
        try:
            raw = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise GuardianIpcContractError("IPC message is not valid UTF-8") from exc
    if not isinstance(raw, str):
        raise GuardianIpcContractError("IPC message must be UTF-8 JSON")
    try:
        encoded = raw.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise GuardianIpcContractError("IPC message contains invalid Unicode") from exc
    if len(encoded) > MAX_MESSAGE_BYTES:
        raise GuardianIpcContractError("IPC message exceeds maximum size")
    try:
        value = json.loads(raw, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
    except GuardianIpcContractError:
        raise
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise GuardianIpcContractError("IPC message is not valid strict JSON") from exc
    if not isinstance(value, dict):
        raise GuardianIpcContractError("IPC message root must be an object")
    return value


def _dump(value: dict[str, Any]) -> str:
    try:
        raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise GuardianIpcContractError("IPC DTO cannot be encoded as strict JSON") from exc
    if len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise GuardianIpcContractError("IPC message exceeds maximum size")
    return raw


def _exact_fields(value: dict[str, Any], required: set[str]) -> None:
    if set(value) != required:
        raise GuardianIpcContractError("IPC message fields do not match the protocol schema")


def _identifier(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise GuardianIpcContractError(f"{field} must be a lowercase 128-bit hex identifier")
    return value


def _digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise GuardianIpcContractError(f"{field} must be a lowercase SHA-256 digest")
    return value


def _bounded_text(value: Any, field: str, maximum: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (not value and not allow_empty):
        raise GuardianIpcContractError(f"{field} is invalid or exceeds its length limit")
    if any(ord(ch) < 0x20 for ch in value):
        raise GuardianIpcContractError(f"{field} contains control characters")
    return value



def _is_forbidden_native_resource_field(key: str) -> bool:
    """Reject native handle/pointer names, including embedded compound forms."""
    # Split only real lower/digit -> upper camel boundaries. All-uppercase
    # compound names intentionally remain intact and are checked by substring.
    camel_normalized = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key)
    folded = camel_normalized.casefold()
    tokens = [part for part in re.split(r"[^a-z0-9]+", folded) if part]
    forbidden_fragments = ("handle", "pointer", "ptr")

    for token in tokens:
        # "handler" is a distinct ordinary word and must remain usable.
        if token == "handler":
            continue
        if any(fragment in token for fragment in forbidden_fragments):
            return True

    # Alternating/mixed casing can defeat camel-boundary splitting. Inspect
    # the unsplit alphanumeric spelling too; an exact camel token "handler"
    # is the sole exception for its overlapping "handle" prefix.
    raw_compact = re.sub(r"[^a-zA-Z0-9]+", "", key).casefold()
    if "handler" not in tokens and any(
            fragment in raw_compact for fragment in forbidden_fragments):
        return True
    return False


def _validate_payload(value: Any, depth: int = 0, budget: list[int] | None = None) -> Any:
    if budget is None:
        budget = [0]
    budget[0] += 1
    if budget[0] > _MAX_JSON_NODES or depth > _MAX_JSON_DEPTH:
        raise GuardianIpcContractError("payload complexity limit exceeded")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        if abs(value) > (2 ** 53 - 1):
            raise GuardianIpcContractError("payload integer is outside the safe JSON range")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise GuardianIpcContractError("payload number must be finite")
        return value
    if isinstance(value, str):
        if len(value) > 8192:
            raise GuardianIpcContractError("payload string is too long")
        return value
    if isinstance(value, list):
        return [_validate_payload(item, depth + 1, budget) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 128:
                raise GuardianIpcContractError("payload object key is invalid")
            if _is_forbidden_native_resource_field(key):
                raise GuardianIpcContractError("payload contains a forbidden native-resource field")
            result[key] = _validate_payload(item, depth + 1, budget)
        return result
    raise GuardianIpcContractError("payload contains a non-JSON value")


def canonical_payload(payload: dict[str, Any]) -> tuple[str, str]:
    if not isinstance(payload, dict):
        raise GuardianIpcContractError("payload must be a JSON object")
    safe = _validate_payload(payload)
    raw = json.dumps(safe, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(raw.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise GuardianIpcContractError("payload exceeds maximum size")
    return raw, hashlib.sha256(raw.encode("utf-8")).hexdigest()


def negotiate_protocol(local: Iterable[tuple[int, int]], peer: Iterable[tuple[int, int]]) -> tuple[int, int]:
    def validate(items: Iterable[tuple[int, int]]) -> set[tuple[int, int]]:
        result: set[tuple[int, int]] = set()
        for item in items:
            if (not isinstance(item, tuple) or len(item) != 2
                    or type(item[0]) is not int or item[0] < 1
                    or type(item[1]) is not int or item[1] < 0):
                raise GuardianIpcContractError("protocol version list is invalid")
            result.add(item)
        return result
    common = validate(local) & validate(peer)
    if not common:
        raise GuardianIpcContractError("no mutually supported protocol version")
    return max(common)


@dataclass(frozen=True)
class GuardianRpcRequest:
    protocol_major: int
    protocol_minor: int
    session_id: str
    request_id: str
    message_id: str
    issued_at_ms: int
    expires_at_ms: int
    nonce: str
    operation: GuardianOperation
    handler_id: str
    capability: str
    payload_json: str
    payload_digest: str
    policy_fingerprint: str
    authorization_ticket: str

    def __post_init__(self) -> None:
        if type(self.protocol_major) is not int or self.protocol_major < 1:
            raise GuardianIpcContractError("protocol_major is invalid")
        if type(self.protocol_minor) is not int or self.protocol_minor < 0:
            raise GuardianIpcContractError("protocol_minor is invalid")
        for field in ("session_id", "request_id", "message_id", "nonce"):
            _identifier(getattr(self, field), field)
        if (type(self.issued_at_ms) is not int or type(self.expires_at_ms) is not int
                or self.issued_at_ms < 0 or self.expires_at_ms <= self.issued_at_ms
                or self.expires_at_ms - self.issued_at_ms > MAX_REQUEST_LIFETIME_MS):
            raise GuardianIpcContractError("request time window is invalid")
        if not isinstance(self.operation, GuardianOperation):
            raise GuardianIpcContractError("operation is unsupported")
        _bounded_text(self.handler_id, "handler_id", 128)
        _bounded_text(self.capability, "capability", 128)
        _digest(self.policy_fingerprint, "policy_fingerprint")
        _bounded_text(self.authorization_ticket, "authorization_ticket", MAX_TICKET_CHARS)
        try:
            payload = json.loads(self.payload_json, object_pairs_hook=_strict_object, parse_constant=_reject_constant)
        except Exception as exc:
            raise GuardianIpcContractError("payload_json is invalid strict JSON") from exc
        canonical, digest = canonical_payload(payload)
        if canonical != self.payload_json:
            raise GuardianIpcContractError("payload_json must be canonical JSON")
        if not hmac.compare_digest(digest, _digest(self.payload_digest, "payload_digest")):
            raise GuardianIpcContractError("payload digest does not match canonical payload")

    @classmethod
    def create(cls, *, session_id: str, request_id: str, message_id: str, issued_at_ms: int,
               expires_at_ms: int, nonce: str, operation: GuardianOperation, handler_id: str,
               capability: str, payload: dict[str, Any], policy_fingerprint: str,
               authorization_ticket: str, protocol_major: int = PROTOCOL_MAJOR,
               protocol_minor: int = PROTOCOL_MINOR) -> "GuardianRpcRequest":
        payload_json, digest = canonical_payload(payload)
        return cls(protocol_major, protocol_minor, session_id, request_id, message_id,
                   issued_at_ms, expires_at_ms, nonce, operation, handler_id, capability,
                   payload_json, digest, policy_fingerprint, authorization_ticket)

    def to_json(self) -> str:
        value = {
            "protocol_major": self.protocol_major, "protocol_minor": self.protocol_minor,
            "session_id": self.session_id, "request_id": self.request_id,
            "message_id": self.message_id, "issued_at_ms": self.issued_at_ms,
            "expires_at_ms": self.expires_at_ms, "nonce": self.nonce,
            "operation": self.operation.value, "handler_id": self.handler_id,
            "capability": self.capability, "payload": json.loads(self.payload_json),
            "payload_digest": self.payload_digest, "policy_fingerprint": self.policy_fingerprint,
            "authorization_ticket": self.authorization_ticket,
        }
        return _dump(value)

    @classmethod
    def from_json(cls, raw: str | bytes) -> "GuardianRpcRequest":
        value = _loads(raw)
        fields = {"protocol_major", "protocol_minor", "session_id", "request_id", "message_id",
                  "issued_at_ms", "expires_at_ms", "nonce", "operation", "handler_id",
                  "capability", "payload", "payload_digest", "policy_fingerprint",
                  "authorization_ticket"}
        _exact_fields(value, fields)
        try:
            payload_json, digest = canonical_payload(value["payload"])
            if not hmac.compare_digest(digest, value["payload_digest"]):
                raise GuardianIpcContractError("payload digest does not match canonical payload")
            return cls(value["protocol_major"], value["protocol_minor"], value["session_id"],
                       value["request_id"], value["message_id"], value["issued_at_ms"],
                       value["expires_at_ms"], value["nonce"], GuardianOperation(value["operation"]),
                       value["handler_id"], value["capability"], payload_json, digest,
                       value["policy_fingerprint"], value["authorization_ticket"])
        except GuardianIpcContractError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise GuardianIpcContractError("request DTO field is invalid") from exc


@dataclass(frozen=True)
class GuardianRpcResponse:
    protocol_major: int
    protocol_minor: int
    session_id: str
    request_id: str
    message_id: str
    guardian_instance_id: str
    owner_generation: int
    result_code: GuardianResultCode
    request_state: GuardianRequestStatus
    logical_resource_ids: tuple[str, ...]
    retryable: bool
    audit_event_id: int

    def __post_init__(self) -> None:
        if type(self.protocol_major) is not int or self.protocol_major < 1:
            raise GuardianIpcContractError("protocol_major is invalid")
        if type(self.protocol_minor) is not int or self.protocol_minor < 0:
            raise GuardianIpcContractError("protocol_minor is invalid")
        for field in ("session_id", "request_id", "message_id", "guardian_instance_id"):
            _identifier(getattr(self, field), field)
        if type(self.owner_generation) is not int or self.owner_generation < 1:
            raise GuardianIpcContractError("owner_generation must be a positive integer")
        if not isinstance(self.result_code, GuardianResultCode):
            raise GuardianIpcContractError("result_code is unsupported")
        if not isinstance(self.request_state, GuardianRequestStatus):
            raise GuardianIpcContractError("request_state is unsupported")
        if (not isinstance(self.logical_resource_ids, tuple)
                or len(self.logical_resource_ids) > 16):
            raise GuardianIpcContractError("logical_resource_ids is invalid")
        for item in self.logical_resource_ids:
            _identifier(item, "logical_resource_id")
        if type(self.retryable) is not bool:
            raise GuardianIpcContractError("retryable must be boolean")
        if type(self.audit_event_id) is not int or self.audit_event_id < 0:
            raise GuardianIpcContractError("audit_event_id is invalid")

    def to_json(self) -> str:
        return _dump({
            "protocol_major": self.protocol_major, "protocol_minor": self.protocol_minor,
            "session_id": self.session_id, "request_id": self.request_id,
            "message_id": self.message_id, "guardian_instance_id": self.guardian_instance_id,
            "owner_generation": self.owner_generation, "result_code": self.result_code.value, "request_state": self.request_state.value,
            "logical_resource_ids": list(self.logical_resource_ids),
            "retryable": self.retryable, "audit_event_id": self.audit_event_id,
        })

    @classmethod
    def from_json(cls, raw: str | bytes) -> "GuardianRpcResponse":
        value = _loads(raw)
        fields = {"protocol_major", "protocol_minor", "session_id", "request_id", "message_id",
                  "guardian_instance_id", "owner_generation", "result_code", "request_state", "logical_resource_ids",
                  "retryable", "audit_event_id"}
        _exact_fields(value, fields)
        try:
            if not isinstance(value["logical_resource_ids"], list):
                raise GuardianIpcContractError("logical_resource_ids must be an array")
            return cls(value["protocol_major"], value["protocol_minor"], value["session_id"],
                       value["request_id"], value["message_id"], value["guardian_instance_id"], value["owner_generation"],
                       GuardianResultCode(value["result_code"]),
                       GuardianRequestStatus(value["request_state"]),
                       tuple(value["logical_resource_ids"]), value["retryable"], value["audit_event_id"])
        except GuardianIpcContractError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise GuardianIpcContractError("response DTO field is invalid") from exc
