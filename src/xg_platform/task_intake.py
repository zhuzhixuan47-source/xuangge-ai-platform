"""Authenticated, idempotent intake for external task proposals.

This module is transport-neutral: it does not open a socket or start an HTTP server.
Only accepted proposals are persisted; acceptance never authorizes execution.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
from typing import Mapping


DEFAULT_TASK_TYPES = frozenset({
    "read_project", "offline_test", "create_backup", "edit_project",
})
DEFAULT_SOURCES = frozenset({"make"})
MAX_BODY_BYTES = 16_384
MAX_MESSAGE_CHARS = 4_000
MAX_CLOCK_SKEW_SECONDS = 300
REQUIRED_FIELDS = {
    "schema_version", "task_id", "task_type", "message", "source", "requested_at",
}


class IntakeRejected(ValueError):
    """A signed proposal failed schema or policy validation."""


def _json_no_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise IntakeRejected("duplicate_json_key")
        result[key] = value
    return result


def _utc_timestamp(value: str) -> datetime:
    if not isinstance(value, str):
        raise IntakeRejected("requested_at_must_be_string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise IntakeRejected("requested_at_must_be_iso8601") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise IntakeRejected("requested_at_timezone_required")
    return parsed


class TaskIntakeService:
    """HMAC-authenticated proposal inbox with persistent nonce/idempotency checks."""

    def __init__(
        self,
        database: str | Path,
        *,
        keyring: Mapping[str, str | bytes],
        allowed_task_types=frozenset(DEFAULT_TASK_TYPES),
        allowed_sources=frozenset(DEFAULT_SOURCES),
        clock_skew_seconds: int = MAX_CLOCK_SKEW_SECONDS,
    ):
        if not isinstance(keyring, Mapping) or not keyring or any(
                not isinstance(k, str) or not k for k in keyring):
            raise ValueError("at least one named authentication key is required")
        # Strict secret types: an int must never become zero bytes via
        # bytes(int); only str (utf-8) or bytes are accepted.
        def _secret_bytes(secret) -> bytes:
            if isinstance(secret, str):
                return secret.encode("utf-8")
            if type(secret) is bytes:
                return secret
            raise ValueError("HMAC secrets must be str or bytes")
        self._keyring = {
            key_id: _secret_bytes(secret)
            for key_id, secret in keyring.items()
        }
        if any(len(secret) < 32 for secret in self._keyring.values()):
            raise ValueError("HMAC secrets must contain at least 32 bytes")
        self.allowed_task_types = frozenset(allowed_task_types)
        self.allowed_sources = frozenset(allowed_sources)
        if not self.allowed_task_types or not self.allowed_sources:
            raise ValueError("allowlists must not be empty")
        if type(clock_skew_seconds) is not int or not 1 <= clock_skew_seconds <= 900:
            raise ValueError("clock_skew_seconds must be between 1 and 900")
        self.clock_skew_seconds = clock_skew_seconds
        self.database = str(database)
        Path(self.database).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS intake_nonces (
                    key_id TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    seen_at INTEGER NOT NULL,
                    PRIMARY KEY (key_id, nonce)
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS task_proposals (
                    task_id TEXT PRIMARY KEY,
                    task_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    source TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status='accepted_for_review')
                )
            """)
            db.commit()
            db.execute("""
                CREATE TABLE IF NOT EXISTS intake_audit (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_at TEXT NOT NULL,
                    key_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    source TEXT NOT NULL,
                    payload_digest TEXT NOT NULL,
                    auth_result TEXT NOT NULL DEFAULT 'authenticated',
                    validation_result TEXT NOT NULL DEFAULT 'valid',
                    outcome TEXT NOT NULL
                )
            """)
            audit_columns = {row[1] for row in db.execute("PRAGMA table_info(intake_audit)")}
            if "auth_result" not in audit_columns:
                db.execute("ALTER TABLE intake_audit ADD COLUMN auth_result TEXT NOT NULL DEFAULT 'authenticated'")
            if "validation_result" not in audit_columns:
                db.execute("ALTER TABLE intake_audit ADD COLUMN validation_result TEXT NOT NULL DEFAULT 'valid'")

    @staticmethod
    def signature(secret: str | bytes, timestamp: str, nonce: str, raw_body: bytes) -> str:
        if isinstance(secret, str):
            key = secret.encode("utf-8")
        elif type(secret) is bytes:
            key = secret
        else:
            raise ValueError("HMAC secret must be str or bytes")
        if not isinstance(timestamp, str) or not isinstance(nonce, str) \
                or not timestamp.isascii() or not nonce.isascii() \
                or not isinstance(raw_body, bytes):
            raise ValueError("timestamp/nonce must be ASCII, body bytes")
        canonical = timestamp.encode("ascii") + b"." + nonce.encode("ascii") + b"." + raw_body
        return "sha256=" + hmac.new(key, canonical, hashlib.sha256).hexdigest()

    @staticmethod
    def _reply(code: int, status: str, **extra) -> dict:
        return {"http_status": code, "status": status, **extra}

    def _audit_authenticated_rejection(self, raw_body: bytes, key_id: str,
                                       nonce: str, current: int, reason: str,
                                       payload: dict | None = None) -> str:
        """Atomically consume an authenticated nonce and audit its rejection."""
        payload = payload if isinstance(payload, dict) else {}
        def safe_text(name: str, limit: int = 128) -> str:
            value = payload.get(name, "")
            return value[:limit] if isinstance(value, str) else ""
        digest = hashlib.sha256(raw_body).hexdigest()
        received_at = datetime.fromtimestamp(current, timezone.utc).isoformat()
        try:
            with closing(sqlite3.connect(self.database, timeout=5, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM intake_nonces WHERE seen_at < ?", (current - 2 * self.clock_skew_seconds,))
                try:
                    db.execute("INSERT INTO intake_nonces(key_id, nonce, seen_at) VALUES (?, ?, ?)", (key_id, nonce, current))
                except sqlite3.IntegrityError:
                    db.rollback()
                    return "replayed"
                db.execute("""INSERT INTO intake_audit
                    (received_at,key_id,task_id,task_type,source,payload_digest,auth_result,validation_result,outcome)
                    VALUES (?,?,?,?,?,?,'authenticated','rejected',?)""",
                    (received_at, key_id, safe_text("task_id"), safe_text("task_type", 64),
                     safe_text("source", 64), digest, reason))
                db.commit()
            return "recorded"
        except sqlite3.Error:
            return "storage_error"

    def _authenticated_rejection_reply(self, raw_body: bytes, key_id: str, nonce: str,
                                       current: int, reason: str, status_code: int,
                                       payload: dict | None = None) -> dict:
        outcome = self._audit_authenticated_rejection(raw_body, key_id, nonce, current, reason, payload)
        if outcome == "replayed":
            return self._reply(409, "rejected", reason="replayed_nonce")
        if outcome != "recorded":
            return self._reply(503, "rejected", reason="intake_storage_unavailable")
        return self._reply(status_code, "rejected", reason=reason)

    def submit(self, raw_body: bytes, headers: Mapping[str, str], *, now: int | None = None) -> dict:
        if not isinstance(raw_body, bytes) or len(raw_body) > MAX_BODY_BYTES:
            return self._reply(413, "rejected", reason="body_too_large_or_invalid")
        if not isinstance(headers, Mapping):
            return self._reply(401, "rejected", reason="authentication_failed")
        normalized = {
            k.lower(): v.strip() for k, v in headers.items()
            if isinstance(k, str) and isinstance(v, str)}
        key_id = normalized.get("x-xg-key-id", "")
        timestamp = normalized.get("x-xg-timestamp", "")
        nonce = normalized.get("x-xg-nonce", "")
        supplied_sig = normalized.get("x-xg-signature", "")
        secret = self._keyring.get(key_id)
        if (secret is None or not re.fullmatch(r"[0-9]{10}", timestamp)
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce)):
            return self._reply(401, "rejected", reason="authentication_failed")
        current = int(time.time()) if now is None else int(now)
        if abs(current - int(timestamp)) > self.clock_skew_seconds:
            return self._reply(401, "rejected", reason="timestamp_out_of_window")
        # Validate signature shape first: compare_digest raises
        # TypeError on non-ASCII str, which must be a 401, not a crash.
        if not re.fullmatch(r"sha256=[0-9a-f]{64}", supplied_sig):
            return self._reply(401, "rejected", reason="authentication_failed")
        expected = self.signature(secret, timestamp, nonce, raw_body)
        if not hmac.compare_digest(supplied_sig, expected):
            return self._reply(401, "rejected", reason="authentication_failed")

        payload = None
        try:
            payload = json.loads(raw_body.decode("utf-8"), object_pairs_hook=_json_no_duplicate_keys)
        except (UnicodeDecodeError, json.JSONDecodeError, IntakeRejected,
                RecursionError):
            return self._authenticated_rejection_reply(raw_body, key_id, nonce, current, "invalid_json", 400)
        if not isinstance(payload, dict) or set(payload) != REQUIRED_FIELDS:
            return self._authenticated_rejection_reply(raw_body, key_id, nonce, current, "schema_mismatch", 422, payload)
        if payload["schema_version"] != "1":
            return self._authenticated_rejection_reply(raw_body, key_id, nonce, current, "unsupported_schema_version", 422, payload)
        task_id = payload["task_id"]
        task_type = payload["task_type"]
        message = payload["message"]
        source = payload["source"]
        if (not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", task_id)
                or not isinstance(task_type, str) or task_type not in self.allowed_task_types
                or not isinstance(message, str) or not message.strip()
                or len(message) > MAX_MESSAGE_CHARS
                or not isinstance(source, str) or source not in self.allowed_sources):
            return self._authenticated_rejection_reply(raw_body, key_id, nonce, current, "field_validation_failed", 422, payload)
        try:
            requested_at = _utc_timestamp(payload["requested_at"]).isoformat()
        except IntakeRejected as exc:
            return self._authenticated_rejection_reply(raw_body, key_id, nonce, current, str(exc), 422, payload)

        canonical_payload = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(canonical_payload).hexdigest()
        received_at = datetime.fromtimestamp(current, timezone.utc).isoformat()
        try:
            with closing(sqlite3.connect(self.database, timeout=5, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("DELETE FROM intake_nonces WHERE seen_at < ?", (current - 2 * self.clock_skew_seconds,))
                try:
                    db.execute(
                        "INSERT INTO intake_nonces(key_id, nonce, seen_at) VALUES (?, ?, ?)",
                        (key_id, nonce, current),
                    )
                except sqlite3.IntegrityError:
                    db.rollback()
                    return self._reply(409, "rejected", reason="replayed_nonce")
                existing = db.execute(
                    "SELECT payload_digest FROM task_proposals WHERE task_id=?", (task_id,)
                ).fetchone()
                if existing:
                    db.execute(
                        """INSERT INTO intake_audit
                        (received_at,key_id,task_id,task_type,source,payload_digest,outcome)
                        VALUES (?,?,?,?,?,?,?)""",
                        (received_at, key_id, task_id, task_type, source, digest, "duplicate" if existing[0] == digest else "idempotency_conflict"),
                    )
                    db.commit()
                    if existing[0] == digest:
                        return self._reply(200, "duplicate", task_id=task_id)
                    return self._reply(409, "rejected", reason="task_id_payload_conflict")
                db.execute(
                    """INSERT INTO task_proposals
                    (task_id,task_type,message,source,requested_at,payload_digest,received_at,status)
                    VALUES (?,?,?,?,?,?,?,'accepted_for_review')""",
                    (task_id, task_type, message.strip(), source, requested_at, digest, received_at),
                )
                db.execute(
                    """INSERT INTO intake_audit
                    (received_at,key_id,task_id,task_type,source,payload_digest,outcome)
                    VALUES (?,?,?,?,?,?,?)""",
                    (received_at, key_id, task_id, task_type, source, digest, "accepted_for_review"),
                )
                db.commit()
        except sqlite3.Error:
            return self._reply(503, "rejected", reason="intake_storage_unavailable")
        return self._reply(202, "accepted_for_review", task_id=task_id, execution_started=False)
