"""Offline Guardian authorization-ticket and durable replay contracts.

No cryptographic algorithm or OS key store is implemented. Production must inject
a reviewed signing provider whose private keys remain outside Gateway/Worker custody.
SQLite durability does not by itself prevent whole-database rollback.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
from contextlib import closing
from ctypes import wintypes
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Protocol

from .guardian_security_contract import validate_service_sid


_ID = re.compile(r"^[0-9a-f]{32}$")
_NONCE = re.compile(r"^[0-9a-f]{64}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_KEY_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAX_TTL_SECONDS = 300


class AuthorizationError(RuntimeError):
    pass


class TicketReplayError(AuthorizationError):
    pass


class TicketConsumeResult(str, Enum):
    CONSUMED = "CONSUMED"
    ALREADY_CONSUMED = "ALREADY_CONSUMED"


class DispatchPrepareResult(str, Enum):
    NEW_PREPARED = "NEW_PREPARED"
    ALREADY_CONSUMED_QUERY_ONLY = "ALREADY_CONSUMED_QUERY_ONLY"
    COMMIT_UNCERTAIN = "COMMIT_UNCERTAIN"


class KeyStatus(str, Enum):
    ACTIVE = "ACTIVE"
    VERIFY_ONLY = "VERIFY_ONLY"
    REVOKED = "REVOKED"
    UNKNOWN = "UNKNOWN"


class AuthorizationKeyProvider(Protocol):
    """HSM/TPM/DPAPI-backed provider; private key bytes are never exported."""
    def active_signing_key_id(self) -> str: ...
    def key_status(self, key_id: str) -> KeyStatus: ...
    def rotate_signing_key(self) -> str: ...
    def revoke_signing_key(self, key_id: str) -> None: ...
    def sign(self, key_id: str, canonical_claims: bytes) -> bytes: ...
    def verify(self, key_id: str, canonical_claims: bytes, signature: bytes) -> bool: ...


@dataclass(frozen=True)
class AuthorizationTicketClaims:
    ticket_id: str
    request_id: str
    issuer_id: str
    audience: str
    gateway_sid: str
    gateway_pid: int
    gateway_creation_filetime: int
    guardian_sid: str
    guardian_pid: int
    guardian_creation_filetime: int
    guardian_instance_id: str
    owner_generation: int
    session_id: str
    connection_binding_id: str
    operation: str
    handler_id: str
    capability: str
    payload_sha256: str
    policy_fingerprint: str
    resource_type: str
    resource_id: str
    issued_at: int
    expires_at: int
    nonce: str

    def __post_init__(self):
        for name in ("ticket_id", "request_id", "session_id", "connection_binding_id"):
            value = getattr(self, name)
            if not isinstance(value, str) or not _ID.fullmatch(value):
                raise AuthorizationError(f"invalid {name}")
        if not isinstance(self.nonce, str) or not _NONCE.fullmatch(self.nonce):
            raise AuthorizationError("nonce must contain 256 random bits")
        validate_service_sid(self.gateway_sid)
        validate_service_sid(self.guardian_sid)
        if not isinstance(self.guardian_instance_id,str) or not _ID.fullmatch(self.guardian_instance_id):
            raise AuthorizationError("invalid guardian_instance_id")
        for name in ("gateway_pid", "gateway_creation_filetime", "guardian_pid",
                     "guardian_creation_filetime", "owner_generation", "issued_at", "expires_at"):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise AuthorizationError(f"invalid {name}")
        if self.expires_at <= self.issued_at or self.expires_at - self.issued_at > _MAX_TTL_SECONDS:
            raise AuthorizationError("ticket lifetime is invalid or exceeds 300 seconds")
        for name in ("payload_sha256", "policy_fingerprint"):
            value = getattr(self, name)
            if not isinstance(value, str) or not _SHA256.fullmatch(value):
                raise AuthorizationError(f"invalid {name}")
        for name, limit in (("issuer_id", 128), ("audience", 128), ("operation", 64),
                            ("handler_id", 128), ("capability", 128),
                            ("resource_type", 64), ("resource_id", 256)):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or len(value) > limit:
                raise AuthorizationError(f"invalid {name}")
        if self.audience != "XGPlatformGuardian":
            raise AuthorizationError("ticket audience is not Guardian")


@dataclass(frozen=True)
class SignedAuthorizationTicket:
    claims: AuthorizationTicketClaims
    key_id: str
    signature: bytes

    def __post_init__(self):
        if not isinstance(self.claims, AuthorizationTicketClaims):
            raise AuthorizationError("ticket claims are required")
        if not isinstance(self.key_id, str) or not _KEY_ID.fullmatch(self.key_id):
            raise AuthorizationError("invalid ticket key id")
        if not isinstance(self.signature, bytes) or not (1 <= len(self.signature) <= 8192):
            raise AuthorizationError("ticket signature is malformed")


@dataclass(frozen=True)
class AuthorizationBinding:
    gateway_sid: str
    gateway_pid: int
    gateway_creation_filetime: int
    guardian_sid: str
    guardian_pid: int
    guardian_creation_filetime: int
    guardian_instance_id: str
    owner_generation: int
    session_id: str
    connection_binding_id: str
    request_id: str
    operation: str
    handler_id: str
    capability: str
    payload_sha256: str
    policy_fingerprint: str
    resource_type: str
    resource_id: str


def canonical_ticket_claims(claims: AuthorizationTicketClaims) -> bytes:
    if not isinstance(claims, AuthorizationTicketClaims):
        raise AuthorizationError("typed ticket claims required")
    value = {name: getattr(claims, name) for name in claims.__dataclass_fields__}
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def ticket_claims_sha256(claims: AuthorizationTicketClaims) -> str:
    return hashlib.sha256(canonical_ticket_claims(claims)).hexdigest()


class _WindowsDatabasePathPin:
    """Keep a no-delete-share Windows handle open for the SQLite path lifetime."""
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _OPEN_EXISTING = 3
    _CREATE_NEW = 1
    _FILE_ATTRIBUTE_NORMAL = 0x00000080
    _ERROR_FILE_EXISTS = 80
    _ERROR_ALREADY_EXISTS = 183

    def __init__(self, path: str):
        if os.name != "nt":
            raise AuthorizationError("authorization ledger requires Windows file-identity pinning")
        self.path = str(Path(path).resolve())
        self._lock = threading.RLock()
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        close_handle = self._kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL
        create = self._kernel32.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        handle = create(self.path, self._GENERIC_READ | self._GENERIC_WRITE,
                        self._FILE_SHARE_READ | self._FILE_SHARE_WRITE, None,
                        self._CREATE_NEW, self._FILE_ATTRIBUTE_NORMAL, None)
        if handle == wintypes.HANDLE(-1).value:
            error = ctypes.get_last_error()
            if error not in (self._ERROR_FILE_EXISTS, self._ERROR_ALREADY_EXISTS):
                raise ctypes.WinError(error)
            handle = create(self.path, self._GENERIC_READ | self._GENERIC_WRITE,
                            self._FILE_SHARE_READ | self._FILE_SHARE_WRITE, None,
                            self._OPEN_EXISTING, self._FILE_ATTRIBUTE_NORMAL, None)
            if handle == wintypes.HANDLE(-1).value:
                raise ctypes.WinError(ctypes.get_last_error())
            self.is_new_database = False
        else:
            self.is_new_database = True
        self.handle = handle

    def close(self):
        # Keep the handle recorded unless Windows confirms closure. A failed
        # CloseHandle must remain visible and retryable; never silently drop it.
        with self._lock:
            handle = getattr(self, "handle", None)
            if handle is not None:
                if not self._kernel32.CloseHandle(handle):
                    error = ctypes.get_last_error()
                    raise AuthorizationError(
                        f"database path pin CloseHandle failed (winerror={error})"
                    )
                self.handle = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


class GuardianAuthorizationLedger:
    """SQLite single-use ticket/nonce ledger and P0-D handshake replay registry."""
    def __init__(self, database: str | Path, *, clock=None):
        self.database = str(database)
        self._lock = threading.RLock()
        self._closed = False
        if clock is not None and not callable(clock):
            raise AuthorizationError("trusted Guardian clock must be callable")
        self._clock = clock
        if self.database == ":memory:":
            raise AuthorizationError("authorization ledger requires a file-backed database")
        # Atomically create/open and retain a Windows handle which denies DELETE
        # sharing. SQLite opens the same path while this pin remains alive, so the
        # path cannot be renamed/replaced between creation and sqlite3.connect.
        self._path_pin = _WindowsDatabasePathPin(self.database)
        self.database = self._path_pin.path
        is_new_database = self._path_pin.is_new_database

        with closing(self._connect(provisioning=True)) as db:
            if is_new_database:
                db.executescript("""
                CREATE TABLE guardian_handshake_replays(
                    session_id TEXT NOT NULL, client_challenge TEXT NOT NULL,
                    server_challenge TEXT NOT NULL, connection_binding_id TEXT NOT NULL,
                    consumed_at INTEGER NOT NULL,
                    PRIMARY KEY(session_id, client_challenge, server_challenge, connection_binding_id));
                CREATE TABLE guardian_issued_tickets(
                    ticket_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
                    nonce TEXT NOT NULL UNIQUE, claims_sha256 TEXT NOT NULL,
                    key_id TEXT NOT NULL, issued_at INTEGER NOT NULL, expires_at INTEGER NOT NULL);
                CREATE TABLE guardian_ticket_revocations(
                    ticket_id TEXT PRIMARY KEY, reason_code TEXT NOT NULL, revoked_at INTEGER NOT NULL);
                CREATE TABLE guardian_key_revocations(
                    key_id TEXT PRIMARY KEY, reason_code TEXT NOT NULL, revoked_at INTEGER NOT NULL);
                CREATE TABLE guardian_ticket_consumptions(
                    ticket_id TEXT PRIMARY KEY, request_id TEXT NOT NULL UNIQUE,
                    nonce TEXT NOT NULL UNIQUE, claims_sha256 TEXT NOT NULL,
                    consumed_at INTEGER NOT NULL,
                    FOREIGN KEY(ticket_id) REFERENCES guardian_issued_tickets(ticket_id));
                CREATE TABLE guardian_authorization_events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL,
                    subject_id TEXT NOT NULL, detail_sha256 TEXT NOT NULL, occurred_at INTEGER NOT NULL);
                CREATE TABLE guardian_authorization_meta(
                    key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE guardian_dispatch_intents(
                    request_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL UNIQUE,
                    guardian_instance_id TEXT NOT NULL,
                    owner_generation INTEGER NOT NULL CHECK(owner_generation > 0),
                    binding_digest TEXT NOT NULL, handler_id TEXT NOT NULL,
                    operation TEXT NOT NULL, payload_sha256 TEXT NOT NULL,
                    policy_fingerprint TEXT NOT NULL, resource_type TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN
                      ('PREPARED','CLAIMED','RUNNING','COMPLETED','FAILED_NO_EFFECT','UNKNOWN_QUARANTINED')),
                    created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                    FOREIGN KEY(ticket_id) REFERENCES guardian_issued_tickets(ticket_id));
                CREATE TABLE guardian_dispatch_events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL,
                    event_type TEXT NOT NULL, detail_sha256 TEXT NOT NULL, occurred_at INTEGER NOT NULL,
                    FOREIGN KEY(request_id) REFERENCES guardian_dispatch_intents(request_id));
                """)
                for name in self._TRIGGER_SPECS:
                    db.execute(self._expected_trigger_sql(name))
                db.execute(self._INTENT_TRANSITION_TRIGGER)
                db.execute("INSERT INTO guardian_authorization_meta(key,value) VALUES('schema_version','3')")
                db.execute("INSERT INTO guardian_authorization_meta(key,value) VALUES('max_seen_utc','0')")
                self._assert_schema_integrity(db)
            try:
                version = db.execute(
                    "SELECT value FROM guardian_authorization_meta WHERE key='schema_version'"
                ).fetchone()
            except sqlite3.Error as exc:
                # Preserve the established fail-closed diagnostic for an existing
                # empty/foreign database: it is not a new ledger to provision.
                self._assert_schema_integrity(db)
                raise AuthorizationError("authorization ledger schema metadata missing or unreadable") from exc
            if version is None:
                raise AuthorizationError("authorization ledger schema version mismatch")
            if version[0] == "1":
                self._migrate_v1_to_v2(db)
                version = db.execute("SELECT value FROM guardian_authorization_meta WHERE key='schema_version'").fetchone()
            if version is not None and version[0] == "2":
                self._migrate_v2_to_v3(db)
            elif version is None or version[0] != "3":
                raise AuthorizationError("authorization ledger schema version mismatch")
            self._assert_schema_integrity(db)

    @classmethod
    def _migrate_v1_to_v2(cls, db):
        legacy = {k:v for k,v in cls._TRIGGER_SPECS.items()
                  if not k.startswith("guardian_dispatch_")}
        rows = db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'").fetchall()
        actual = {row[0]:row[1] for row in rows}
        if set(actual) != set(legacy):
            raise AuthorizationError("v1 migration refused; legacy trigger set mismatch")
        for name, (table, operation, message) in legacy.items():
            expected = (f"CREATE TRIGGER {name} BEFORE {operation} ON {table} "
                        f"BEGIN SELECT RAISE(ABORT,'{message}'); END")
            if cls._normalize_trigger_sql(actual[name]) != cls._normalize_trigger_sql(expected):
                raise AuthorizationError("v1 migration refused; legacy trigger definition mismatch")
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE guardian_dispatch_intents(
                request_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL UNIQUE,
                guardian_instance_id TEXT NOT NULL, owner_generation INTEGER NOT NULL CHECK(owner_generation > 0),
                binding_digest TEXT NOT NULL, handler_id TEXT NOT NULL, operation TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL, policy_fingerprint TEXT NOT NULL,
                resource_type TEXT NOT NULL, resource_id TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN
                  ('PREPARED','CLAIMED','RUNNING','COMPLETED','FAILED_NO_EFFECT','UNKNOWN_QUARANTINED')),
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                FOREIGN KEY(ticket_id) REFERENCES guardian_issued_tickets(ticket_id))""")
            db.execute("""CREATE TABLE guardian_dispatch_events(
                event_id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL,
                event_type TEXT NOT NULL, detail_sha256 TEXT NOT NULL, occurred_at INTEGER NOT NULL,
                FOREIGN KEY(request_id) REFERENCES guardian_dispatch_intents(request_id))""")
            for name in cls._TRIGGER_SPECS:
                if name.startswith("guardian_dispatch_"):
                    db.execute(cls._expected_trigger_sql(name))
            db.execute(cls._INTENT_TRANSITION_TRIGGER_V2)
            db.execute("UPDATE guardian_authorization_meta SET value='2' WHERE key='schema_version'")
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    _TRIGGER_SPECS = {
        "guardian_handshake_replays_no_update": ("guardian_handshake_replays", "UPDATE", "handshake replay records are append-only"),
        "guardian_handshake_replays_no_delete": ("guardian_handshake_replays", "DELETE", "handshake replay records are append-only"),
        "guardian_issued_tickets_no_update": ("guardian_issued_tickets", "UPDATE", "issued tickets are immutable"),
        "guardian_issued_tickets_no_delete": ("guardian_issued_tickets", "DELETE", "issued tickets are immutable"),
        "guardian_ticket_revocations_no_update": ("guardian_ticket_revocations", "UPDATE", "ticket revocations are append-only"),
        "guardian_ticket_revocations_no_delete": ("guardian_ticket_revocations", "DELETE", "ticket revocations are append-only"),
        "guardian_key_revocations_no_update": ("guardian_key_revocations", "UPDATE", "key revocations are append-only"),
        "guardian_key_revocations_no_delete": ("guardian_key_revocations", "DELETE", "key revocations are append-only"),
        "guardian_ticket_consumptions_no_update": ("guardian_ticket_consumptions", "UPDATE", "ticket consumptions are immutable"),
        "guardian_ticket_consumptions_no_delete": ("guardian_ticket_consumptions", "DELETE", "ticket consumptions are immutable"),
        "guardian_authorization_events_no_update": ("guardian_authorization_events", "UPDATE", "authorization events are append-only"),
        "guardian_authorization_events_no_delete": ("guardian_authorization_events", "DELETE", "authorization events are append-only"),
        "guardian_dispatch_events_no_update": ("guardian_dispatch_events", "UPDATE", "dispatch events are append-only"),
        "guardian_dispatch_events_no_delete": ("guardian_dispatch_events", "DELETE", "dispatch events are append-only"),
        "guardian_dispatch_intents_no_delete": ("guardian_dispatch_intents", "DELETE", "dispatch intents are durable"),
    }

    _INTENT_TRANSITION_TRIGGER_V2 = (
        "CREATE TRIGGER guardian_dispatch_intents_transition BEFORE UPDATE ON guardian_dispatch_intents "
        "WHEN OLD.request_id != NEW.request_id OR OLD.ticket_id != NEW.ticket_id "
        "OR OLD.guardian_instance_id != NEW.guardian_instance_id OR OLD.owner_generation != NEW.owner_generation "
        "OR OLD.binding_digest != NEW.binding_digest OR OLD.handler_id != NEW.handler_id "
        "OR OLD.operation != NEW.operation OR OLD.payload_sha256 != NEW.payload_sha256 "
        "OR OLD.policy_fingerprint != NEW.policy_fingerprint OR OLD.resource_type != NEW.resource_type "
        "OR OLD.resource_id != NEW.resource_id OR OLD.created_at != NEW.created_at "
        "OR NEW.updated_at < OLD.updated_at OR NOT ((OLD.state='PREPARED' AND NEW.state='CLAIMED') "
        "OR (OLD.state='CLAIMED' AND NEW.state IN ('RUNNING','FAILED_NO_EFFECT','UNKNOWN_QUARANTINED')) "
        "OR (OLD.state='RUNNING' AND NEW.state IN ('COMPLETED','FAILED_NO_EFFECT','UNKNOWN_QUARANTINED'))) "
        "BEGIN SELECT RAISE(ABORT,'invalid dispatch intent transition'); END"
    )

    _INTENT_TRANSITION_TRIGGER = (
        "CREATE TRIGGER guardian_dispatch_intents_transition BEFORE UPDATE ON guardian_dispatch_intents "
        "WHEN OLD.request_id != NEW.request_id OR OLD.ticket_id != NEW.ticket_id "
        "OR OLD.guardian_instance_id != NEW.guardian_instance_id OR OLD.owner_generation != NEW.owner_generation "
        "OR OLD.binding_digest != NEW.binding_digest OR OLD.handler_id != NEW.handler_id "
        "OR OLD.operation != NEW.operation OR OLD.payload_sha256 != NEW.payload_sha256 "
        "OR OLD.policy_fingerprint != NEW.policy_fingerprint OR OLD.resource_type != NEW.resource_type "
        "OR OLD.resource_id != NEW.resource_id OR OLD.created_at != NEW.created_at "
        "OR NEW.updated_at < OLD.updated_at OR NOT ((OLD.state='PREPARED' AND NEW.state IN ('CLAIMED','FAILED_NO_EFFECT')) "
        "OR (OLD.state='CLAIMED' AND NEW.state IN ('RUNNING','FAILED_NO_EFFECT','UNKNOWN_QUARANTINED')) "
        "OR (OLD.state='RUNNING' AND NEW.state IN ('COMPLETED','FAILED_NO_EFFECT','UNKNOWN_QUARANTINED'))) "
        "BEGIN SELECT RAISE(ABORT,'invalid dispatch intent transition'); END"
    )

    @classmethod
    def _migrate_v2_to_v3(cls, db):
        actual = {row[0]:row[1] for row in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'").fetchall()}
        if cls._normalize_trigger_sql(actual.get("guardian_dispatch_intents_transition")) != cls._normalize_trigger_sql(cls._INTENT_TRANSITION_TRIGGER_V2):
            raise AuthorizationError("v2 migration refused; dispatch transition trigger mismatch")
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DROP TRIGGER guardian_dispatch_intents_transition")
            db.execute(cls._INTENT_TRANSITION_TRIGGER)
            db.execute("UPDATE guardian_authorization_meta SET value='3' WHERE key='schema_version' AND value='2'")
            if db.execute("SELECT changes()").fetchone()[0] != 1:
                raise AuthorizationError("v2 migration schema marker CAS failed")
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    @classmethod
    def _expected_trigger_sql(cls, name):
        table, operation, message = cls._TRIGGER_SPECS[name]
        return (
            f"CREATE TRIGGER {name} BEFORE {operation} ON {table} "
            f"BEGIN SELECT RAISE(ABORT,'{message}'); END"
        )

    @staticmethod
    def _normalize_trigger_sql(sql):
        if not isinstance(sql, str):
            return ""
        return "".join(sql.split()).casefold()

    @classmethod
    def _authorizer(cls, action, arg1, arg2, database, trigger):
        denied = {
            sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE,
            sqlite3.SQLITE_CREATE_TEMP_INDEX, sqlite3.SQLITE_CREATE_TEMP_TABLE,
            sqlite3.SQLITE_CREATE_TEMP_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_VIEW,
            sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
            sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
            sqlite3.SQLITE_DROP_TEMP_INDEX, sqlite3.SQLITE_DROP_TEMP_TABLE,
            sqlite3.SQLITE_DROP_TEMP_TRIGGER, sqlite3.SQLITE_DROP_TEMP_VIEW,
            sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
            sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
        }
        if action in denied:
            return sqlite3.SQLITE_DENY
        # All PRAGMA statements are denied after the connection's fixed settings
        # have been applied. The ledger has no runtime PRAGMA dependency.
        if action == sqlite3.SQLITE_PRAGMA:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    @classmethod
    def _assert_schema_integrity(cls, db):
        rows=db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'").fetchall()
        actual={row[0]:row[1] for row in rows}
        expected_names = set(cls._TRIGGER_SPECS) | {"guardian_dispatch_intents_transition"}
        if set(actual) != expected_names:
            raise AuthorizationError("authorization ledger integrity failure; trigger set mismatch")
        for name in cls._TRIGGER_SPECS:
            expected=cls._normalize_trigger_sql(cls._expected_trigger_sql(name))
            observed=cls._normalize_trigger_sql(actual[name])
            if observed != expected:
                raise AuthorizationError("authorization ledger integrity failure; trigger definition mismatch")
        if cls._normalize_trigger_sql(actual["guardian_dispatch_intents_transition"]) != cls._normalize_trigger_sql(cls._INTENT_TRANSITION_TRIGGER):
            raise AuthorizationError("authorization ledger integrity failure; dispatch transition trigger mismatch")
    
    def close(self):
        """Wait for in-flight ledger operations, then release the path pin."""
        lock = getattr(self, "_lock", None)
        if lock is None:
            return
        with lock:
            self._closed = True
            pin = getattr(self, "_path_pin", None)
            if pin is not None:
                # Clear the reference only after CloseHandle succeeds. If it
                # fails, the ledger stays closed and a later close() can retry.
                pin.close()
                self._path_pin = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def _connect(self, *, provisioning=False):
        if getattr(self, "_closed", False):
            raise AuthorizationError("authorization ledger is closed")
        db = sqlite3.connect(self.database, timeout=15, isolation_level=None)
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        try:
            if not provisioning:
                db.set_authorizer(self._authorizer)
                self._assert_schema_integrity(db)
            return db
        except BaseException:
            db.close()
            raise

    def _now(self) -> int:
        import time
        value = self._clock() if self._clock is not None else int(time.time())
        if type(value) is not int or value <= 0:
            raise AuthorizationError("trusted Guardian clock returned an invalid timestamp")
        return value

    @staticmethod
    def _begin(db):
        db.execute("BEGIN IMMEDIATE")

    @staticmethod
    def _commit(db):
        db.execute("COMMIT")

    def consume_once(self, session_id: str, client_challenge: str,
                     server_challenge: str, connection_binding_id: str) -> bool:
        for name, value in (("session_id", session_id), ("connection_binding_id", connection_binding_id)):
            if not isinstance(value, str) or not _ID.fullmatch(value):
                raise AuthorizationError(f"invalid handshake {name}")
        for value in (client_challenge, server_challenge):
            if not isinstance(value, str) or not _NONCE.fullmatch(value):
                raise AuthorizationError("invalid handshake challenge")
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                db.execute(
                    "INSERT INTO guardian_handshake_replays VALUES(?,?,?,?,?)",
                    (session_id, client_challenge, server_challenge, connection_binding_id, self._now()))
                db.execute("COMMIT")
                return True
            except sqlite3.IntegrityError:
                db.execute("ROLLBACK")
                return False
            except BaseException:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def register_issued_ticket(self, ticket: SignedAuthorizationTicket) -> None:
        if not isinstance(ticket, SignedAuthorizationTicket):
            raise AuthorizationError("signed ticket required")
        c = ticket.claims
        digest = ticket_claims_sha256(c)
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                db.execute("INSERT INTO guardian_issued_tickets VALUES(?,?,?,?,?,?,?)",
                           (c.ticket_id,c.request_id,c.nonce,digest,ticket.key_id,c.issued_at,c.expires_at))
                db.execute("INSERT INTO guardian_authorization_events(event_type,subject_id,detail_sha256,occurred_at) VALUES('ISSUED',?,?,?)",
                           (c.ticket_id,digest,self._now()))
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def revoke_ticket(self, ticket_id: str, reason_code: str) -> None:
        if not isinstance(ticket_id,str) or not _ID.fullmatch(ticket_id):
            raise AuthorizationError("invalid ticket id")
        if not isinstance(reason_code,str) or not reason_code or len(reason_code)>64:
            raise AuthorizationError("invalid revocation reason")
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                db.execute("INSERT INTO guardian_ticket_revocations VALUES(?,?,?)",
                           (ticket_id,reason_code,self._now()))
                digest=hashlib.sha256(reason_code.encode("utf-8")).hexdigest()
                db.execute("INSERT INTO guardian_authorization_events(event_type,subject_id,detail_sha256,occurred_at) VALUES('TICKET_REVOKED',?,?,?)",
                           (ticket_id,digest,self._now()))
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def revoke_key(self, key_id: str, reason_code: str) -> None:
        if not isinstance(key_id,str) or not _KEY_ID.fullmatch(key_id):
            raise AuthorizationError("invalid key id")
        if not isinstance(reason_code,str) or not reason_code or len(reason_code)>64:
            raise AuthorizationError("invalid revocation reason")
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                db.execute("INSERT INTO guardian_key_revocations VALUES(?,?,?)",
                           (key_id,reason_code,self._now()))
                digest=hashlib.sha256(reason_code.encode("utf-8")).hexdigest()
                db.execute("INSERT INTO guardian_authorization_events(event_type,subject_id,detail_sha256,occurred_at) VALUES('KEY_REVOKED',?,?,?)",
                           (key_id,digest,self._now()))
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def prepare_dispatch(self, ticket: SignedAuthorizationTicket, binding: AuthorizationBinding,
                         key_provider: AuthorizationKeyProvider) -> DispatchPrepareResult:
        if not isinstance(ticket, SignedAuthorizationTicket) or not isinstance(binding, AuthorizationBinding):
            raise AuthorizationError("typed ticket and authenticated request binding are required")
        c = ticket.claims
        digest = ticket_claims_sha256(c)
        expected = {name:getattr(binding,name) for name in binding.__dataclass_fields__}
        actual = {name:getattr(c,name) for name in binding.__dataclass_fields__}
        if actual != expected:
            raise AuthorizationError("ticket claims do not match authenticated request context")
        current = self._now()
        if current < c.issued_at or current >= c.expires_at:
            raise AuthorizationError("ticket is not currently valid")
        try:
            status = key_provider.key_status(ticket.key_id)
            if status not in (KeyStatus.ACTIVE, KeyStatus.VERIFY_ONLY):
                raise AuthorizationError("ticket signing key is revoked or unavailable")
            verified = key_provider.verify(ticket.key_id, canonical_ticket_claims(c), ticket.signature)
        except AuthorizationError:
            raise
        except BaseException as exc:
            raise AuthorizationError("ticket signature verification failed closed") from exc
        if verified is not True:
            raise AuthorizationError("ticket signature is invalid")
        binding_digest = hashlib.sha256(json.dumps(expected, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                row = db.execute("SELECT request_id,nonce,claims_sha256,key_id,issued_at,expires_at FROM guardian_issued_tickets WHERE ticket_id=?",
                                 (c.ticket_id,)).fetchone()
                if row != (c.request_id,c.nonce,digest,ticket.key_id,c.issued_at,c.expires_at):
                    raise AuthorizationError("ticket is not registered or issued metadata changed")
                if db.execute("SELECT 1 FROM guardian_ticket_revocations WHERE ticket_id=?", (c.ticket_id,)).fetchone():
                    raise AuthorizationError("ticket has been revoked")
                if db.execute("SELECT 1 FROM guardian_key_revocations WHERE key_id=?", (ticket.key_id,)).fetchone():
                    raise AuthorizationError("ticket signing key has been revoked")
                max_seen = int(db.execute("SELECT value FROM guardian_authorization_meta WHERE key='max_seen_utc'").fetchone()[0])
                if current < max_seen:
                    raise AuthorizationError("Guardian UTC clock moved backwards; authorization ledger is quarantined")
                prior = db.execute("SELECT ticket_id,claims_sha256 FROM guardian_ticket_consumptions WHERE request_id=?",
                                   (c.request_id,)).fetchone()
                if prior:
                    if prior != (c.ticket_id,digest):
                        raise TicketReplayError("request id already consumed by a different ticket")
                    db.execute("COMMIT")
                    return DispatchPrepareResult.ALREADY_CONSUMED_QUERY_ONLY
                db.execute("INSERT INTO guardian_ticket_consumptions VALUES(?,?,?,?,?)",
                           (c.ticket_id,c.request_id,c.nonce,digest,current))
                db.execute("""INSERT INTO guardian_dispatch_intents
                    (request_id,ticket_id,guardian_instance_id,owner_generation,binding_digest,handler_id,
                     operation,payload_sha256,policy_fingerprint,resource_type,resource_id,state,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,'PREPARED',?,?)""",
                    (c.request_id,c.ticket_id,c.guardian_instance_id,c.owner_generation,binding_digest,
                     c.handler_id,c.operation,c.payload_sha256,c.policy_fingerprint,c.resource_type,c.resource_id,current,current))
                db.execute("INSERT INTO guardian_dispatch_events(request_id,event_type,detail_sha256,occurred_at) VALUES(?,?,?,?)",
                           (c.request_id,"PREPARED",binding_digest,current))
                db.execute("UPDATE guardian_authorization_meta SET value=? WHERE key='max_seen_utc'", (str(current),))
                db.execute("INSERT INTO guardian_authorization_events(event_type,subject_id,detail_sha256,occurred_at) VALUES('CONSUMED_AND_PREPARED',?,?,?)",
                           (c.ticket_id,digest,current))
                try:
                    self._commit(db)
                except BaseException:
                    return DispatchPrepareResult.COMMIT_UNCERTAIN
                return DispatchPrepareResult.NEW_PREPARED
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def consume_ticket(self, ticket: SignedAuthorizationTicket, binding: AuthorizationBinding,
                       key_provider: AuthorizationKeyProvider) -> TicketConsumeResult:
        result = self.prepare_dispatch(ticket, binding, key_provider)
        if result is DispatchPrepareResult.NEW_PREPARED:
            return TicketConsumeResult.CONSUMED
        if result is DispatchPrepareResult.ALREADY_CONSUMED_QUERY_ONLY:
            return TicketConsumeResult.ALREADY_CONSUMED
        raise AuthorizationError("commit outcome uncertain; Guardian must fence and recover by request_id")

    def get_dispatch_intent(self, request_id: str):
        if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
            raise AuthorizationError("invalid dispatch request_id")
        with self._lock, closing(self._connect()) as db:
            return db.execute("""SELECT request_id,ticket_id,guardian_instance_id,owner_generation,
                binding_digest,handler_id,operation,payload_sha256,policy_fingerprint,resource_type,
                resource_id,state,created_at,updated_at FROM guardian_dispatch_intents WHERE request_id=?""",
                (request_id,)).fetchone()

    def start_dispatch_intent(self, request_id: str, owner_generation: int, binding_digest: str) -> bool:
        if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
            raise AuthorizationError("invalid dispatch request_id")
        if type(owner_generation) is not int or owner_generation <= 0:
            raise AuthorizationError("owner_generation must be a positive integer")
        if not isinstance(binding_digest, str) or not _SHA256.fullmatch(binding_digest):
            raise AuthorizationError("invalid dispatch binding digest")
        current = self._now()
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                cursor = db.execute("""UPDATE guardian_dispatch_intents SET state='RUNNING',updated_at=?
                    WHERE request_id=? AND state='CLAIMED' AND owner_generation=? AND binding_digest=?""",
                    (current,request_id,owner_generation,binding_digest))
                if cursor.rowcount == 1:
                    db.execute("INSERT INTO guardian_dispatch_events(request_id,event_type,detail_sha256,occurred_at) VALUES(?,?,?,?)",
                               (request_id,"RUNNING",binding_digest,current))
                    db.execute("COMMIT")
                    return True
                db.execute("COMMIT")
                return False
            except BaseException:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def complete_dispatch_intent(self, request_id: str, owner_generation: int, binding_digest: str) -> bool:
        if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
            raise AuthorizationError("invalid dispatch request_id")
        if type(owner_generation) is not int or owner_generation <= 0:
            raise AuthorizationError("owner_generation must be a positive integer")
        if not isinstance(binding_digest, str) or not _SHA256.fullmatch(binding_digest):
            raise AuthorizationError("invalid dispatch binding digest")
        current = self._now()
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                cursor = db.execute("""UPDATE guardian_dispatch_intents SET state='COMPLETED',updated_at=?
                    WHERE request_id=? AND state='RUNNING' AND owner_generation=? AND binding_digest=?""",
                    (current,request_id,owner_generation,binding_digest))
                if cursor.rowcount == 1:
                    db.execute("INSERT INTO guardian_dispatch_events(request_id,event_type,detail_sha256,occurred_at) VALUES(?,?,?,?)",
                               (request_id,"COMPLETED",binding_digest,current))
                    db.execute("COMMIT")
                    return True
                db.execute("COMMIT")
                return False
            except BaseException:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def verify_integrity(self) -> bool:
        """Verify the protected schema/trigger contract and v3 marker on the restricted connection."""
        with self._lock, closing(self._connect()) as db:
            self._assert_schema_integrity(db)
            # _assert_schema_integrity uses this ledger's restricted connection and
            # validates the protected schema/trigger contract; arbitrary PRAGMAs are denied.
            version=db.execute("SELECT value FROM guardian_authorization_meta WHERE key='schema_version'").fetchone()
            if version is None or version[0] != "3":
                raise AuthorizationError("authorization ledger schema v3 is required by Composition Root")
            return True

    def dispatch_recovery_candidates(self):
        """Read-only snapshot of intents requiring post-restart classification."""
        with self._lock, closing(self._connect()) as db:
            return tuple(db.execute("""SELECT request_id,guardian_instance_id,owner_generation,state
                FROM guardian_dispatch_intents WHERE state IN ('PREPARED','CLAIMED','RUNNING')
                ORDER BY created_at,request_id""").fetchall())

    def unresolved_unknown_dispatch_intents(self):
        """UNKNOWN_QUARANTINED intents with no audited resolution (P0-G).

        An UNKNOWN outcome means a handler may have produced an effect that
        was never durably recorded. It must block every later composition
        (not only the process that classified it) until an operator audit
        proves whether the effect occurred and records that resolution.
        """
        with self._lock, closing(self._connect()) as db:
            return tuple(db.execute("""SELECT request_id,guardian_instance_id,owner_generation,state
                FROM guardian_dispatch_intents
                WHERE state='UNKNOWN_QUARANTINED' AND NOT EXISTS (
                    SELECT 1 FROM guardian_dispatch_events
                    WHERE guardian_dispatch_events.request_id=guardian_dispatch_intents.request_id
                      AND event_type='UNKNOWN_AUDIT_RESOLVED')
                ORDER BY created_at,request_id""").fetchall())

    def resolve_unknown_dispatch_intent_after_audit(self, request_id: str, *,
            audit_record_id: str, evidence_sha256: str) -> bool:
        """Record an audited UNKNOWN resolution; never replays the handler.

        The intent state stays UNKNOWN_QUARANTINED forever (terminal); the
        append-only audit event is what unblocks later compositions. The
        audit record id is bound by digest, not stored in plaintext,
        matching every other dispatch event. Returns False when the intent
        is not UNKNOWN or was already resolved.
        """
        if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
            raise AuthorizationError("invalid dispatch request_id")
        if not isinstance(audit_record_id, str) or not audit_record_id.strip():
            raise AuthorizationError("a durable audit record id is required to resolve an UNKNOWN intent")
        if not isinstance(evidence_sha256, str) or not _SHA256.fullmatch(evidence_sha256):
            raise AuthorizationError("audit evidence digest must be lowercase SHA-256")
        current=self._now()
        detail=hashlib.sha256(json.dumps({
            "request_id":request_id,"audit_record_id":audit_record_id,
            "evidence_sha256":evidence_sha256,
        },sort_keys=True,separators=(",",":")).encode("utf-8")).hexdigest()
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                row=db.execute("SELECT state FROM guardian_dispatch_intents WHERE request_id=?",
                               (request_id,)).fetchone()
                if row is None or row[0] != "UNKNOWN_QUARANTINED":
                    db.execute("ROLLBACK")
                    return False
                if db.execute("""SELECT 1 FROM guardian_dispatch_events
                        WHERE request_id=? AND event_type='UNKNOWN_AUDIT_RESOLVED'""",
                        (request_id,)).fetchone():
                    db.execute("ROLLBACK")
                    return False
                db.execute("""INSERT INTO guardian_dispatch_events
                    (request_id,event_type,detail_sha256,occurred_at) VALUES(?,?,?,?)""",
                    (request_id,"UNKNOWN_AUDIT_RESOLVED",detail,current))
                try:
                    self._commit(db)
                except BaseException as exc:
                    raise AuthorizationError(
                        "UNKNOWN audit resolution commit outcome uncertain; "
                        "Guardian must remain RECOVERY_ONLY") from exc
                return True
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def dispatch_events(self, request_id: str):
        if not isinstance(request_id,str) or not _ID.fullmatch(request_id):
            raise AuthorizationError("invalid dispatch request_id")
        with self._lock, closing(self._connect()) as db:
            return tuple(db.execute("""SELECT event_id,event_type,detail_sha256,occurred_at
                FROM guardian_dispatch_events WHERE request_id=? ORDER BY event_id""",(request_id,)).fetchall())

    def reconcile_dispatch_intents_after_restart(self, recovery_instance_id: str,
            recovery_owner_generation: int, recovery_evidence_sha256: str):
        """Classify old intents only after an externally established new-owner fence.

        The evidence digest is an audit binding, not cryptographic proof by itself.
        Production must call this only after the real owner-fence/TPM generation
        contract has been verified by the composition root.
        """
        if not isinstance(recovery_instance_id,str) or not _ID.fullmatch(recovery_instance_id):
            raise AuthorizationError("invalid recovery Guardian instance id")
        if type(recovery_owner_generation) is not int or recovery_owner_generation <= 0:
            raise AuthorizationError("recovery owner_generation must be a positive integer")
        if not isinstance(recovery_evidence_sha256,str) or not _SHA256.fullmatch(recovery_evidence_sha256):
            raise AuthorizationError("recovery evidence digest must be lowercase SHA-256")
        current=self._now()
        outcomes=[]
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                rows=db.execute("""SELECT request_id,guardian_instance_id,owner_generation,state,binding_digest
                    FROM guardian_dispatch_intents WHERE state IN ('PREPARED','CLAIMED','RUNNING')
                    ORDER BY created_at,request_id""").fetchall()
                if any(row[2] >= recovery_owner_generation for row in rows):
                    raise AuthorizationError("recovery owner_generation must exceed every pending intent generation")
                for request_id,old_instance,old_generation,state,binding_digest in rows:
                    if old_instance == recovery_instance_id:
                        raise AuthorizationError("recovery must use a distinct Guardian process instance id")
                    target="UNKNOWN_QUARANTINED" if state=="RUNNING" else "FAILED_NO_EFFECT"
                    event_type="RECOVERY_UNKNOWN_QUARANTINED" if target=="UNKNOWN_QUARANTINED" else "RECOVERY_FAILED_NO_EFFECT"
                    detail=hashlib.sha256(json.dumps({
                        "request_id":request_id,"old_instance":old_instance,"old_generation":old_generation,
                        "old_state":state,"new_instance":recovery_instance_id,
                        "new_generation":recovery_owner_generation,"binding_digest":binding_digest,
                        "recovery_evidence_sha256":recovery_evidence_sha256,"target":target,
                    },sort_keys=True,separators=(",",":")).encode("utf-8")).hexdigest()
                    cursor=db.execute("""UPDATE guardian_dispatch_intents SET state=?,updated_at=?
                        WHERE request_id=? AND state=? AND owner_generation=? AND binding_digest=?""",
                        (target,current,request_id,state,old_generation,binding_digest))
                    if cursor.rowcount!=1:
                        raise AuthorizationError("recovery intent CAS failed; recovery batch aborted")
                    db.execute("""INSERT INTO guardian_dispatch_events
                        (request_id,event_type,detail_sha256,occurred_at) VALUES(?,?,?,?)""",
                        (request_id,event_type,detail,current))
                    outcomes.append((request_id,state,target))
                try:
                    self._commit(db)
                except BaseException as exc:
                    raise AuthorizationError("recovery commit outcome uncertain; Guardian must remain RECOVERY_ONLY") from exc
                return tuple(outcomes)
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def claim_dispatch_intent(self, request_id: str, owner_generation: int, binding_digest: str) -> bool:
        if not isinstance(request_id, str) or not _ID.fullmatch(request_id):
            raise AuthorizationError("invalid dispatch request_id")
        if type(owner_generation) is not int or owner_generation <= 0:
            raise AuthorizationError("owner_generation must be a positive integer")
        if not isinstance(binding_digest, str) or not _SHA256.fullmatch(binding_digest):
            raise AuthorizationError("invalid dispatch binding digest")
        current = self._now()
        with self._lock, closing(self._connect()) as db:
            self._begin(db)
            try:
                self._assert_schema_integrity(db)
                cursor = db.execute("""UPDATE guardian_dispatch_intents SET state='CLAIMED',updated_at=?
                    WHERE request_id=? AND state='PREPARED' AND owner_generation=? AND binding_digest=?""",
                    (current,request_id,owner_generation,binding_digest))
                if cursor.rowcount == 1:
                    db.execute("INSERT INTO guardian_dispatch_events(request_id,event_type,detail_sha256,occurred_at) VALUES(?,?,?,?)",
                               (request_id,"CLAIMED",binding_digest,current))
                    db.execute("COMMIT")
                    return True
                db.execute("COMMIT")
                return False
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise



class GuardianTicketIssuer:
    """Approval-authority-side signer; deploy separately from Gateway and Workers.

    This class does not decide whether a human approval is valid. Only the trusted
    approval workflow may call issue() after its own policy and approval checks.
    """
    def __init__(self, ledger: GuardianAuthorizationLedger, key_provider: AuthorizationKeyProvider):
        if ledger is None or key_provider is None:
            raise AuthorizationError("approval ledger and protected key provider are required")
        self.ledger=ledger
        self.key_provider=key_provider

    def issue(self, claims: AuthorizationTicketClaims) -> SignedAuthorizationTicket:
        if not isinstance(claims,AuthorizationTicketClaims):
            raise AuthorizationError("typed authorization claims are required")
        try:
            key_id=self.key_provider.active_signing_key_id()
            if not isinstance(key_id,str) or not _KEY_ID.fullmatch(key_id):
                raise AuthorizationError("active signing key id is invalid")
            if self.key_provider.key_status(key_id) is not KeyStatus.ACTIVE:
                raise AuthorizationError("active signing key is not available")
            signature=self.key_provider.sign(key_id,canonical_ticket_claims(claims))
            ticket=SignedAuthorizationTicket(claims,key_id,signature)
            self.ledger.register_issued_ticket(ticket)
            return ticket
        except AuthorizationError:
            raise
        except BaseException as exc:
            raise AuthorizationError("ticket issuance failed closed") from exc

    def rotate_signing_key(self) -> str:
        try:
            key_id=self.key_provider.rotate_signing_key()
            if not isinstance(key_id,str) or not _KEY_ID.fullmatch(key_id):
                raise AuthorizationError("rotated key id is invalid")
            if self.key_provider.active_signing_key_id() != key_id:
                raise AuthorizationError("key provider did not activate the rotated key")
            if self.key_provider.key_status(key_id) is not KeyStatus.ACTIVE:
                raise AuthorizationError("rotated key is not active")
            return key_id
        except AuthorizationError:
            raise
        except BaseException as exc:
            raise AuthorizationError("key rotation failed closed") from exc

    def revoke_signing_key(self, key_id: str, reason_code: str) -> None:
        if not isinstance(key_id,str) or not _KEY_ID.fullmatch(key_id):
            raise AuthorizationError("invalid key id")
        try:
            # Persist the Guardian-side deny first. If provider revocation then fails,
            # every ticket under this key remains rejected by the durable ledger.
            self.ledger.revoke_key(key_id,reason_code)
            self.key_provider.revoke_signing_key(key_id)
        except BaseException as exc:
            raise AuthorizationError("key revocation outcome is unknown; Guardian must fail closed") from exc


class GuardianTicketVerifier:
    """Guardian-side signature verifier plus durable one-time authorization consumer."""
    def __init__(self, ledger: GuardianAuthorizationLedger, key_provider: AuthorizationKeyProvider):
        if ledger is None or key_provider is None:
            raise AuthorizationError("Guardian ledger and protected key provider are required")
        self.ledger=ledger
        self.key_provider=key_provider

    def verify_and_consume(self, ticket: SignedAuthorizationTicket,
                           binding: AuthorizationBinding) -> TicketConsumeResult:
        return self.ledger.consume_ticket(ticket,binding,self.key_provider)
