"""Offline persistent Guardian ledger with evidence-gated resource reconciliation.

No OS handles are persisted. Evidence is authenticated by an explicitly
configured trusted OS adapter key; production key custody is out of scope.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping


class GuardianLedgerError(RuntimeError): pass
class DuplicateGuardianRequest(GuardianLedgerError): pass
class CapacityExceeded(GuardianLedgerError): pass
class InvalidOSErrorEvidence(GuardianLedgerError): pass


class GuardianRequestState(str, Enum):
    PREPARED="PREPARED"; CONTAINED="CONTAINED"; AUTHORIZED="AUTHORIZED"
    STARTED="STARTED"; COMPLETING="COMPLETING"; ABORTING="ABORTING"
    TERMINATION_CONFIRMED="TERMINATION_CONFIRMED"; RESOURCES_CLOSED="RESOURCES_CLOSED"
    CLOSED="CLOSED"; UNKNOWN_QUARANTINED="UNKNOWN_QUARANTINED"

_ALLOWED={
 GuardianRequestState.PREPARED:{GuardianRequestState.CONTAINED,GuardianRequestState.ABORTING,GuardianRequestState.UNKNOWN_QUARANTINED},
 GuardianRequestState.CONTAINED:{GuardianRequestState.AUTHORIZED,GuardianRequestState.ABORTING,GuardianRequestState.UNKNOWN_QUARANTINED},
 GuardianRequestState.AUTHORIZED:{GuardianRequestState.STARTED,GuardianRequestState.ABORTING,GuardianRequestState.UNKNOWN_QUARANTINED},
 GuardianRequestState.STARTED:{GuardianRequestState.COMPLETING,GuardianRequestState.ABORTING,GuardianRequestState.UNKNOWN_QUARANTINED},
 GuardianRequestState.COMPLETING:{GuardianRequestState.TERMINATION_CONFIRMED,GuardianRequestState.UNKNOWN_QUARANTINED},
 GuardianRequestState.ABORTING:{GuardianRequestState.TERMINATION_CONFIRMED,GuardianRequestState.UNKNOWN_QUARANTINED},
 GuardianRequestState.TERMINATION_CONFIRMED:{GuardianRequestState.RESOURCES_CLOSED,GuardianRequestState.UNKNOWN_QUARANTINED},
 GuardianRequestState.RESOURCES_CLOSED:{GuardianRequestState.CLOSED,GuardianRequestState.UNKNOWN_QUARANTINED},
 GuardianRequestState.UNKNOWN_QUARANTINED:{GuardianRequestState.RESOURCES_CLOSED},
 GuardianRequestState.CLOSED:set(),
}
_RESOURCES={"worker_terminated","pipe_closed","job_closed","worker_handles_closed"}
_EVIDENCE_KINDS=_RESOURCES|{"worker_identity"}


def _canonical_evidence(adapter_id: str, request_id: str, generation: int, kind: str,
                        observed_value: str, observed_at: str, nonce: str) -> bytes:
    return json.dumps([adapter_id,request_id,generation,kind,observed_value,observed_at,nonce],separators=(",",":"),ensure_ascii=True).encode("ascii")


@dataclass(frozen=True)
class OSAdapterEvidence:
    adapter_id: str
    request_id: str
    recovery_generation: int
    kind: str
    observed_value: str
    observed_at: str
    nonce: str
    signature_hex: str

    @classmethod
    def sign(cls, *, adapter_id: str, request_id: str, recovery_generation: int,
             kind: str, observed_value: str, key: bytes, observed_at: str | None=None,
             nonce: str | None=None) -> "OSAdapterEvidence":
        """Adapter-side signing helper. The key must remain inside trusted adapter custody."""
        at=observed_at or datetime.now(timezone.utc).isoformat(timespec="microseconds")
        n=nonce or secrets.token_hex(16)
        payload=_canonical_evidence(adapter_id,request_id,recovery_generation,kind,observed_value,at,n)
        return cls(adapter_id,request_id,recovery_generation,kind,observed_value,at,n,
                   hmac.new(key,payload,hashlib.sha256).hexdigest())


@dataclass(frozen=True)
class GuardianRequest:
    request_id:str; handler_id:str; gateway_pid:int; gateway_sid:str
    arguments_sha256:str; policy_fingerprint:str; protocol_version:int
    state:GuardianRequestState; worker_pid:int|None; worker_created_at:str|None
    worker_identity_generation:int|None; recovery_generation:int
    worker_terminated:bool; pipe_closed:bool; job_closed:bool; worker_handles_closed:bool
    created_at:str; updated_at:str; terminal_at:str|None; reason_code:str|None


class GuardianLedger:
    """SQLite ledger with atomic capacity reservations and generation-bound OS evidence."""
    def __init__(self,database:str|Path,*,max_active_requests:int=64,
                 trusted_os_adapter_keys:Mapping[str,bytes]|None=None):
        if type(max_active_requests) is not int or max_active_requests<1:
            raise ValueError("max_active_requests must be a positive integer")
        self.database=str(database); self.max_active_requests=max_active_requests
        self._lock=threading.RLock()
        self._trusted_keys=dict(trusted_os_adapter_keys or {})
        for name,key in self._trusted_keys.items():
            if not isinstance(name,str) or not name or not isinstance(key,bytes) or len(key)<32:
                raise ValueError("trusted OS adapter IDs require keys of at least 32 bytes")
        with closing(self._connect()) as db:
            # Whole schema init/migration is ONE write transaction:
            # concurrent openers serialize on BEGIN IMMEDIATE instead of
            # racing DROP/CREATE TRIGGER and ALTER TABLE in autocommit
            # (the multi-process capacity-race flake: "trigger already
            # exists"), and one commit replaces ~15 fsyncs per open.
            db.execute("BEGIN IMMEDIATE")
            try:
                requests_existed=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='guardian_requests'").fetchone() is not None
                db.execute("CREATE TABLE IF NOT EXISTS guardian_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL)")
                db.execute("""CREATE TABLE IF NOT EXISTS guardian_quarantine_fence_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL CHECK(action IN ('LATCH','CLEAR_AFTER_AUDIT')),
                    reason TEXT NOT NULL,
                    audit_record_id TEXT,
                    created_at TEXT NOT NULL
                )""")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_quarantine_fence_events_no_update BEFORE UPDATE ON guardian_quarantine_fence_events BEGIN SELECT RAISE(ABORT,'quarantine fence events are append-only'); END")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_quarantine_fence_events_no_delete BEFORE DELETE ON guardian_quarantine_fence_events BEGIN SELECT RAISE(ABORT,'quarantine fence events are append-only'); END")
                db.execute("""CREATE TABLE IF NOT EXISTS guardian_quarantine_recovery_audits (
                    audit_record_id TEXT PRIMARY KEY,
                    evidence_sha256 TEXT NOT NULL CHECK(length(evidence_sha256)=64),
                    created_at TEXT NOT NULL
                )""")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_quarantine_recovery_audits_no_update BEFORE UPDATE ON guardian_quarantine_recovery_audits BEGIN SELECT RAISE(ABORT,'quarantine recovery audits are append-only'); END")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_quarantine_recovery_audits_no_delete BEFORE DELETE ON guardian_quarantine_recovery_audits BEGIN SELECT RAISE(ABORT,'quarantine recovery audits are append-only'); END")
                audit_cols={row[1] for row in db.execute("PRAGMA table_info(guardian_quarantine_recovery_audits)").fetchall()}
                if "latch_event_id" not in audit_cols:
                    # Existing audit records are deliberately left unbound (NULL);
                    # they cannot clear a later latch and require a fresh audit.
                    db.execute("ALTER TABLE guardian_quarantine_recovery_audits ADD COLUMN latch_event_id INTEGER")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_quarantine_audit_must_bind_latch BEFORE INSERT ON guardian_quarantine_recovery_audits WHEN NEW.latch_event_id IS NULL OR NOT EXISTS(SELECT 1 FROM guardian_quarantine_fence_events WHERE event_id=NEW.latch_event_id AND action='LATCH') BEGIN SELECT RAISE(ABORT,'recovery audit must bind an existing LATCH event'); END")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_quarantine_clear_event_requires_latest_latch BEFORE INSERT ON guardian_quarantine_fence_events WHEN NEW.action='CLEAR_AFTER_AUDIT' AND NOT EXISTS(SELECT 1 FROM guardian_quarantine_recovery_audits a WHERE a.audit_record_id=NEW.audit_record_id AND a.latch_event_id=(SELECT event_id FROM guardian_quarantine_fence_events WHERE action='LATCH' ORDER BY event_id DESC LIMIT 1)) BEGIN SELECT RAISE(ABORT,'clear event must reference an audit bound to the latest LATCH'); END")
                db.execute("DROP TRIGGER IF EXISTS guardian_quarantine_fence_clear_requires_audit")
                db.execute("CREATE TRIGGER guardian_quarantine_fence_clear_requires_audit BEFORE UPDATE OF value ON guardian_meta WHEN OLD.key='quarantine_fenced' AND OLD.value='1' AND NEW.value='0' AND NOT EXISTS(SELECT 1 FROM guardian_quarantine_fence_events c JOIN guardian_quarantine_recovery_audits a ON a.audit_record_id=c.audit_record_id WHERE c.event_id=(SELECT event_id FROM guardian_quarantine_fence_events WHERE action='CLEAR_AFTER_AUDIT' ORDER BY event_id DESC LIMIT 1) AND a.latch_event_id=(SELECT event_id FROM guardian_quarantine_fence_events WHERE action='LATCH' ORDER BY event_id DESC LIMIT 1)) BEGIN SELECT RAISE(ABORT,'quarantine fence clear requires an audit bound to the latest LATCH'); END")
                fence_schema=db.execute("SELECT value FROM guardian_meta WHERE key='quarantine_fence_schema'").fetchone()
                if fence_schema is None:
                    # One-time additive migration for ledgers created before this latch existed.
                    db.execute("INSERT OR IGNORE INTO guardian_meta(key,value) VALUES('quarantine_fenced','0')")
                    db.execute("INSERT INTO guardian_meta(key,value) VALUES('quarantine_fence_schema','1')")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_quarantine_fence_no_delete BEFORE DELETE ON guardian_meta WHEN OLD.key='quarantine_fenced' BEGIN SELECT RAISE(ABORT,'quarantine fence latch cannot be deleted'); END")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_quarantine_fence_clear_requires_audit BEFORE UPDATE OF value ON guardian_meta WHEN OLD.key='quarantine_fenced' AND OLD.value='1' AND NEW.value='0' AND NOT EXISTS(SELECT 1 FROM guardian_quarantine_recovery_audits WHERE audit_record_id=(SELECT audit_record_id FROM guardian_quarantine_fence_events WHERE action='CLEAR_AFTER_AUDIT' ORDER BY event_id DESC LIMIT 1)) BEGIN SELECT RAISE(ABORT,'quarantine fence clear requires durable audit event'); END")
                db.execute("""CREATE TABLE IF NOT EXISTS guardian_requests (
                    request_id TEXT PRIMARY KEY, handler_id TEXT NOT NULL,
                    gateway_pid INTEGER NOT NULL CHECK(gateway_pid>0), gateway_sid TEXT NOT NULL,
                    arguments_sha256 TEXT NOT NULL, policy_fingerprint TEXT NOT NULL,
                    protocol_version INTEGER NOT NULL CHECK(protocol_version>0), state TEXT NOT NULL,
                    worker_pid INTEGER, worker_created_at TEXT, worker_identity_generation INTEGER,
                    recovery_generation INTEGER NOT NULL DEFAULT 0,
                    worker_terminated INTEGER NOT NULL DEFAULT 0 CHECK(worker_terminated IN (0,1)),
                    pipe_closed INTEGER NOT NULL DEFAULT 0 CHECK(pipe_closed IN (0,1)),
                    job_closed INTEGER NOT NULL DEFAULT 0 CHECK(job_closed IN (0,1)),
                    worker_handles_closed INTEGER NOT NULL DEFAULT 0 CHECK(worker_handles_closed IN (0,1)),
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL, terminal_at TEXT, reason_code TEXT)""")
                db.execute("""CREATE TABLE IF NOT EXISTS guardian_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL,
                    from_state TEXT, to_state TEXT NOT NULL, occurred_at TEXT NOT NULL, reason_code TEXT,
                    FOREIGN KEY(request_id) REFERENCES guardian_requests(request_id))""")
                db.execute("""CREATE TABLE IF NOT EXISTS guardian_os_evidence (
                    evidence_id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL,
                    recovery_generation INTEGER NOT NULL, kind TEXT NOT NULL, adapter_id TEXT NOT NULL, nonce TEXT NOT NULL,
                    evidence_sha256 TEXT NOT NULL, observed_at TEXT NOT NULL,
                    UNIQUE(adapter_id,nonce), FOREIGN KEY(request_id) REFERENCES guardian_requests(request_id))""")
                db.execute("CREATE INDEX IF NOT EXISTS idx_guardian_requests_state ON guardian_requests(state)")
                cols={r[1] for r in db.execute("PRAGMA table_info(guardian_requests)").fetchall()}
                prior_user_version=int(db.execute("PRAGMA user_version").fetchone()[0])
                gate_existed=db.execute("SELECT 1 FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone() is not None
                # Existing r2 databases also need the r3 gate: r2 may already have migrated r1 rows without invalidating their flags.
                legacy_schema=requests_existed and (prior_user_version<3 or not gate_existed or "worker_identity_generation" not in cols or "recovery_generation" not in cols)
                # Migration, legacy-flag invalidation, and the durable close gate are one transaction.
                if "worker_identity_generation" not in cols: db.execute("ALTER TABLE guardian_requests ADD COLUMN worker_identity_generation INTEGER")
                if "recovery_generation" not in cols: db.execute("ALTER TABLE guardian_requests ADD COLUMN recovery_generation INTEGER NOT NULL DEFAULT 0")
                db.execute("INSERT OR IGNORE INTO guardian_meta(key,value) VALUES('recovery_generation','0')")
                db.execute("INSERT OR IGNORE INTO guardian_meta(key,value) VALUES('migration_reconciliation_required',?)",("1" if legacy_schema else "0",))
                if legacy_schema:
                    db.execute("UPDATE guardian_requests SET worker_terminated=0,pipe_closed=0,job_closed=0,worker_handles_closed=0,worker_identity_generation=NULL")
                row=db.execute("SELECT value FROM guardian_meta WHERE key='capacity_limit'").fetchone()
                if row is None: db.execute("INSERT INTO guardian_meta(key,value) VALUES('capacity_limit',?)",(str(max_active_requests),))
                elif int(row[0])!=max_active_requests: raise GuardianLedgerError("configured capacity differs from durable ledger capacity")
                db.execute("PRAGMA user_version=3")
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def _connect(self)->sqlite3.Connection:
        db=sqlite3.connect(self.database,timeout=15,isolation_level=None)
        db.execute("PRAGMA busy_timeout=15000"); db.execute("PRAGMA foreign_keys=ON"); db.execute("PRAGMA synchronous=FULL")
        return db
    @staticmethod
    def _now()->str:return datetime.now(timezone.utc).isoformat(timespec="microseconds")
    @staticmethod
    def _digest(value:str,field:str)->str:
        if not isinstance(value,str) or not re.fullmatch(r"[0-9a-f]{64}",value):raise ValueError(f"{field} must be lowercase SHA-256")
        return value
    def _generation(self,db:sqlite3.Connection)->int:
        return int(db.execute("SELECT value FROM guardian_meta WHERE key='recovery_generation'").fetchone()[0])
    def _row(self,db:sqlite3.Connection,request_id:str)->GuardianRequest|None:
        r=db.execute("SELECT request_id,handler_id,gateway_pid,gateway_sid,arguments_sha256,policy_fingerprint,protocol_version,state,worker_pid,worker_created_at,worker_identity_generation,recovery_generation,worker_terminated,pipe_closed,job_closed,worker_handles_closed,created_at,updated_at,terminal_at,reason_code FROM guardian_requests WHERE request_id=?",(request_id,)).fetchone()
        if r is None:return None
        return GuardianRequest(r[0],r[1],r[2],r[3],r[4],r[5],r[6],GuardianRequestState(r[7]),r[8],r[9],r[10],r[11],bool(r[12]),bool(r[13]),bool(r[14]),bool(r[15]),r[16],r[17],r[18],r[19])
    def get(self,request_id:str)->GuardianRequest|None:
        with closing(self._connect()) as db:return self._row(db,request_id)

    def _verify_evidence(self,db:sqlite3.Connection,e:OSAdapterEvidence,*,request_id:str,kind:str)->GuardianRequest:
        row=self._row(db,request_id)
        if row is None:raise GuardianLedgerError("unknown request_id")
        if not isinstance(e,OSAdapterEvidence) or e.request_id!=request_id or e.kind!=kind or e.recovery_generation!=row.recovery_generation:
            raise InvalidOSErrorEvidence("OS evidence identity, kind, or recovery generation mismatch")
        key=self._trusted_keys.get(e.adapter_id)
        if key is None:raise InvalidOSErrorEvidence("OS adapter is not trusted by this ledger instance")
        if not re.fullmatch(r"[0-9a-f]{32}",e.nonce) or not isinstance(e.observed_value,str) or not e.observed_value:
            raise InvalidOSErrorEvidence("malformed OS evidence")
        payload=_canonical_evidence(e.adapter_id,e.request_id,e.recovery_generation,e.kind,e.observed_value,e.observed_at,e.nonce)
        expected=hmac.new(key,payload,hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected,e.signature_hex):raise InvalidOSErrorEvidence("OS evidence signature invalid")
        return row
    def _store_evidence(self,db:sqlite3.Connection,e:OSAdapterEvidence)->None:
        payload=_canonical_evidence(e.adapter_id,e.request_id,e.recovery_generation,e.kind,e.observed_value,e.observed_at,e.nonce)
        digest=hashlib.sha256(payload+bytes.fromhex(e.signature_hex)).hexdigest()
        db.execute("INSERT INTO guardian_os_evidence(request_id,recovery_generation,kind,adapter_id,nonce,evidence_sha256,observed_at) VALUES(?,?,?,?,?,?,?)",
                   (e.request_id,e.recovery_generation,e.kind,e.adapter_id,e.nonce,digest,e.observed_at))

    def prepare(self,*,request_id:str,handler_id:str,gateway_pid:int,gateway_sid:str,
                arguments_sha256:str,policy_fingerprint:str,protocol_version:int=1)->tuple[GuardianRequest,bool]:
        if not isinstance(request_id,str) or not re.fullmatch(r"[0-9a-f]{32}",request_id):raise ValueError("request_id must be 32 lowercase hex")
        if not isinstance(handler_id,str) or not handler_id or len(handler_id)>128:raise ValueError("handler_id invalid")
        if type(gateway_pid)is not int or gateway_pid<=0:raise ValueError("gateway_pid invalid")
        if not isinstance(gateway_sid,str) or not gateway_sid.startswith("S-1-") or len(gateway_sid)>184:raise ValueError("gateway_sid invalid")
        self._digest(arguments_sha256,"arguments_sha256");self._digest(policy_fingerprint,"policy_fingerprint")
        if type(protocol_version)is not int or not 1<=protocol_version<=65535:raise ValueError("protocol_version invalid")
        now=self._now(); values=(handler_id,gateway_pid,gateway_sid,arguments_sha256,policy_fingerprint,protocol_version)
        with self._lock,closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                existing=self._row(db,request_id)
                if existing:
                    actual=(existing.handler_id,existing.gateway_pid,existing.gateway_sid,existing.arguments_sha256,existing.policy_fingerprint,existing.protocol_version)
                    if actual!=values:raise DuplicateGuardianRequest("request_id reused with different identity")
                    db.execute("COMMIT");return existing,False
                gate=db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()
                if gate is None or gate[0]!="0":raise GuardianLedgerError("current-generation resource reconciliation must finish before new requests are accepted")
                used=int(db.execute("SELECT COUNT(*) FROM guardian_requests WHERE state!='CLOSED'").fetchone()[0])
                if used>=self.max_active_requests:raise CapacityExceeded("Guardian active request capacity exhausted")
                generation=self._generation(db)
                db.execute("INSERT INTO guardian_requests(request_id,handler_id,gateway_pid,gateway_sid,arguments_sha256,policy_fingerprint,protocol_version,state,recovery_generation,created_at,updated_at) VALUES(?,?,?,?,?,?,?,'PREPARED',?,?,?)",
                           (request_id,*values,generation,now,now))
                if db.execute("SELECT changes()").fetchone()[0]!=1:raise GuardianLedgerError("request reservation insert rowcount mismatch")
                db.execute("INSERT INTO guardian_events(request_id,from_state,to_state,occurred_at) VALUES(?,NULL,'PREPARED',?)",(request_id,now))
                result=self._row(db,request_id);db.execute("COMMIT");return result,True
            except Exception:
                if db.in_transaction:db.execute("ROLLBACK")
                raise

    def transition(self,request_id:str,*,expected:GuardianRequestState,target:GuardianRequestState,reason_code:str|None=None)->GuardianRequest:
        if not isinstance(expected,GuardianRequestState) or not isinstance(target,GuardianRequestState):raise ValueError("state values required")
        if target not in _ALLOWED[expected]:raise GuardianLedgerError("state transition not permitted")
        if reason_code is not None and (not isinstance(reason_code,str) or not re.fullmatch(r"[A-Z0-9_]{1,64}",reason_code)):raise ValueError("invalid reason_code")
        now=self._now()
        with self._lock,closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row=self._row(db,request_id)
                if row is None:raise GuardianLedgerError("unknown request_id")
                if row.state is not expected:raise GuardianLedgerError("CAS rejected: state mismatch")
                cur=db.execute("UPDATE guardian_requests SET state=?,updated_at=?,reason_code=?,terminal_at=? WHERE request_id=? AND state=?",
                    (target.value,now,reason_code,now if target is GuardianRequestState.CLOSED else row.terminal_at,request_id,expected.value))
                if cur.rowcount!=1:raise GuardianLedgerError("CAS update rowcount mismatch")
                db.execute("INSERT INTO guardian_events(request_id,from_state,to_state,occurred_at,reason_code) VALUES(?,?,?,?,?)",(request_id,expected.value,target.value,now,reason_code))
                result=self._row(db,request_id);db.execute("COMMIT");return result
            except Exception:
                if db.in_transaction:db.execute("ROLLBACK")
                raise

    def record_worker_identity(self,request_id:str,*,worker_pid:int,created_at:str,evidence:OSAdapterEvidence|None=None)->GuardianRequest:
        if type(worker_pid)is not int or worker_pid<=0:raise ValueError("worker_pid must be positive")
        if not isinstance(created_at,str) or not created_at:raise ValueError("created_at required")
        with self._lock,closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row=self._row(db,request_id)
                if row is None:raise GuardianLedgerError("unknown request_id")
                if row.state not in {GuardianRequestState.PREPARED,GuardianRequestState.CONTAINED,GuardianRequestState.UNKNOWN_QUARANTINED}:
                    raise GuardianLedgerError("worker identity cannot be recorded in this state")
                if row.state is GuardianRequestState.UNKNOWN_QUARANTINED:
                    if evidence is None:raise InvalidOSErrorEvidence("recovery evidence required to add Worker identity in quarantine")
                    self._verify_evidence(db,evidence,request_id=request_id,kind="worker_identity")
                    if evidence.observed_value!=f"{worker_pid}:{created_at}":raise InvalidOSErrorEvidence("Worker identity differs from signed OS evidence")
                    self._store_evidence(db,evidence)
                elif evidence is not None:
                    self._verify_evidence(db,evidence,request_id=request_id,kind="worker_identity")
                    if evidence.observed_value!=f"{worker_pid}:{created_at}":raise InvalidOSErrorEvidence("Worker identity differs from signed OS evidence")
                    self._store_evidence(db,evidence)
                if row.worker_pid is not None and (row.worker_pid!=worker_pid or row.worker_created_at!=created_at):raise GuardianLedgerError("Worker identity immutable")
                cur=db.execute("UPDATE guardian_requests SET worker_pid=?,worker_created_at=?,worker_identity_generation=?,updated_at=? WHERE request_id=? AND state=?",
                    (worker_pid,created_at,row.recovery_generation,self._now(),request_id,row.state.value))
                if cur.rowcount!=1:raise GuardianLedgerError("Worker identity update rowcount mismatch")
                result=self._row(db,request_id);db.execute("COMMIT");return result
            except Exception:
                if db.in_transaction:db.execute("ROLLBACK")
                raise

    def confirm_resource_closed(self,request_id:str,resource:str,*,evidence:OSAdapterEvidence)->GuardianRequest:
        if resource not in _RESOURCES:raise ValueError("unknown Guardian resource")
        with self._lock,closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row=self._verify_evidence(db,evidence,request_id=request_id,kind=resource)
                if row.state not in {GuardianRequestState.TERMINATION_CONFIRMED,GuardianRequestState.UNKNOWN_QUARANTINED}:
                    raise GuardianLedgerError("resource closure evidence is not accepted before termination confirmation")
                if evidence.observed_value!="CLOSED":raise InvalidOSErrorEvidence("OS adapter evidence must attest CLOSED")
                self._store_evidence(db,evidence)
                cur=db.execute(f"UPDATE guardian_requests SET {resource}=1,updated_at=? WHERE request_id=? AND state=? AND recovery_generation=?",
                    (self._now(),request_id,row.state.value,row.recovery_generation))
                if cur.rowcount!=1:raise GuardianLedgerError("resource confirmation rowcount mismatch")
                result=self._row(db,request_id);db.execute("COMMIT");return result
            except Exception:
                if db.in_transaction:db.execute("ROLLBACK")
                raise

    def close_if_resources_confirmed(self,request_id:str,*,evidence_by_resource:dict[str,OSAdapterEvidence]|None=None)->GuardianRequest:
        now=self._now()
        with self._lock,closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row=self._row(db,request_id)
                if row is None:raise GuardianLedgerError("unknown request_id")
                if row.state not in {GuardianRequestState.TERMINATION_CONFIRMED,GuardianRequestState.UNKNOWN_QUARANTINED}:raise GuardianLedgerError("termination must be confirmed")
                gate=db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()
                if gate is None or gate[0] not in {"0","1"}:raise GuardianLedgerError("migration reconciliation gate missing or invalid")
                if gate[0]=="1":
                    if not isinstance(evidence_by_resource,dict) or set(evidence_by_resource)!=set(_RESOURCES):
                        raise GuardianLedgerError("gate release requires an atomic bundle of all four current-generation resource proofs")
                    for kind in _RESOURCES:
                        proof=evidence_by_resource[kind]
                        self._verify_evidence(db,proof,request_id=request_id,kind=kind)
                        if proof.observed_value!="CLOSED":raise InvalidOSErrorEvidence("OS adapter evidence must attest CLOSED")
                        self._store_evidence(db,proof)
                        cur=db.execute(f"UPDATE guardian_requests SET {kind}=1,updated_at=? WHERE request_id=? AND state=? AND recovery_generation=?",
                            (now,request_id,row.state.value,row.recovery_generation))
                        if cur.rowcount!=1:raise GuardianLedgerError(f"atomic resource confirmation rowcount mismatch for {kind}")
                    row=self._row(db,request_id)
                if row.worker_identity_generation!=row.recovery_generation and row.worker_pid is not None:raise GuardianLedgerError("Worker identity not reconciled for current generation")
                if not all(getattr(row,x) for x in _RESOURCES):raise GuardianLedgerError("all four current-generation OS confirmations required")
                evidence_kinds={r[0] for r in db.execute("SELECT DISTINCT kind FROM guardian_os_evidence WHERE request_id=? AND recovery_generation=?",(request_id,row.recovery_generation)).fetchall()}
                if not set(_RESOURCES).issubset(evidence_kinds):raise GuardianLedgerError("four verified evidence records for this request and current generation are required")
                for kind in _RESOURCES:
                    proof=db.execute("SELECT 1 FROM guardian_os_evidence WHERE request_id=? AND recovery_generation=? AND kind=? LIMIT 1",(request_id,row.recovery_generation,kind)).fetchone()
                    if proof is None:raise GuardianLedgerError(f"missing verified current-generation evidence for {kind}")
                cur=db.execute("UPDATE guardian_requests SET state='RESOURCES_CLOSED',updated_at=? WHERE request_id=? AND state=? AND recovery_generation=?",
                    (now,request_id,row.state.value,row.recovery_generation))
                if cur.rowcount!=1:raise GuardianLedgerError("RESOURCES_CLOSED CAS rowcount mismatch")
                db.execute("INSERT INTO guardian_events(request_id,from_state,to_state,occurred_at,reason_code) VALUES(?,?, 'RESOURCES_CLOSED',?, 'OS_RESOURCES_RECONCILED')",(request_id,row.state.value,now))
                cur=db.execute("UPDATE guardian_requests SET state='CLOSED',updated_at=?,terminal_at=?,reason_code='OS_RESOURCES_RECONCILED' WHERE request_id=? AND state='RESOURCES_CLOSED' AND recovery_generation=?",
                    (now,now,request_id,row.recovery_generation))
                if cur.rowcount!=1:raise GuardianLedgerError("CLOSED CAS rowcount mismatch")
                db.execute("INSERT INTO guardian_events(request_id,from_state,to_state,occurred_at,reason_code) VALUES(?,'RESOURCES_CLOSED','CLOSED',?,'OS_RESOURCES_RECONCILED')",(request_id,now))
                remaining=int(db.execute("SELECT COUNT(*) FROM guardian_requests WHERE state!='CLOSED'").fetchone()[0])
                if remaining==0:
                    cur=db.execute("UPDATE guardian_meta SET value='0' WHERE key='migration_reconciliation_required' AND value='1'")
                    if cur.rowcount not in (0,1):raise GuardianLedgerError("migration gate release rowcount mismatch")
                result=self._row(db,request_id);db.execute("COMMIT");return result
            except Exception:
                if db.in_transaction:db.execute("ROLLBACK")
                raise

    def recover_after_restart(self)->int:
        now=self._now()
        with self._lock,closing(self._connect()) as db:
            # Persist the fail-closed gate before recovery work. If the following
            # generation/quarantine transaction aborts or the process crashes,
            # this committed gate remains set for the next process to observe.
            cur=db.execute("UPDATE guardian_meta SET value='1' WHERE key='migration_reconciliation_required'")
            if cur.rowcount!=1:raise GuardianLedgerError("migration reconciliation gate missing")
            db.execute("BEGIN IMMEDIATE")
            try:
                generation=self._generation(db)+1
                db.execute("UPDATE guardian_meta SET value=? WHERE key='recovery_generation'",(str(generation),))
                rows=db.execute("SELECT request_id,state FROM guardian_requests WHERE state!='CLOSED'").fetchall()
                for request_id,state in rows:
                    cur=db.execute("UPDATE guardian_requests SET state='UNKNOWN_QUARANTINED',recovery_generation=?,worker_identity_generation=NULL,worker_terminated=0,pipe_closed=0,job_closed=0,worker_handles_closed=0,updated_at=?,reason_code='RESTART_RECONCILIATION_REQUIRED' WHERE request_id=? AND state!='CLOSED'",
                        (generation,now,request_id))
                    if cur.rowcount!=1:raise GuardianLedgerError("restart quarantine rowcount mismatch")
                    if state!=GuardianRequestState.UNKNOWN_QUARANTINED.value:
                        db.execute("INSERT INTO guardian_events(request_id,from_state,to_state,occurred_at,reason_code) VALUES(?,?, 'UNKNOWN_QUARANTINED',?,'RESTART_RECONCILIATION_REQUIRED')",(request_id,state,now))
                # With no non-CLOSED requests there are no OS resources to reconcile.
                # Release the precommitted gate inside this recovery transaction so an
                # empty ledger cannot become permanently unable to accept new work.
                if not rows:
                    cur=db.execute("UPDATE guardian_meta SET value='0' WHERE key='migration_reconciliation_required' AND value='1'")
                    if cur.rowcount!=1:raise GuardianLedgerError("empty-ledger recovery gate release failed")
                # When requests exist, recovery only begins a new generation; the gate
                # remains set until every request has a complete current-generation bundle.
                db.execute("COMMIT");return len(rows)
            except Exception:
                if db.in_transaction:db.execute("ROLLBACK")
                raise

    def non_closed_requests(self)->tuple[GuardianRequest,...]:
        """Return immutable snapshots of requests that still reserve OS resources."""
        with closing(self._connect()) as db:
            ids=[r[0] for r in db.execute("SELECT request_id FROM guardian_requests WHERE state!='CLOSED' ORDER BY created_at,request_id").fetchall()]
            return tuple(row for request_id in ids if (row:=self._row(db,request_id)) is not None)

    def active_count(self)->int:
        with closing(self._connect()) as db:return int(db.execute("SELECT COUNT(*) FROM guardian_requests WHERE state!='CLOSED'").fetchone()[0])
    def current_recovery_generation(self)->int:
        with closing(self._connect()) as db:return self._generation(db)
    def events(self,request_id:str)->tuple[tuple[Any,...],...]:
        with closing(self._connect()) as db:return tuple(db.execute("SELECT from_state,to_state,occurred_at,reason_code FROM guardian_events WHERE request_id=? ORDER BY event_id",(request_id,)).fetchall())


    def verify_integrity(self)->bool:
        """Verify SQLite/schema metadata without clearing migration or quarantine gates."""
        with closing(self._connect()) as db:
            integrity=db.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0]!="ok":
                raise GuardianLedgerError("Guardian resource ledger SQLite integrity check failed")
            if db.execute("PRAGMA foreign_key_check").fetchall():
                raise GuardianLedgerError("Guardian resource ledger foreign-key check failed")
            version=int(db.execute("PRAGMA user_version").fetchone()[0])
            if version!=3:
                raise GuardianLedgerError("Guardian resource ledger schema v3 is required")
            for key,allowed in (("quarantine_fenced",{"0","1"}),
                                ("migration_reconciliation_required",{"0","1"}),
                                ("recovery_generation",None)):
                row=db.execute("SELECT value FROM guardian_meta WHERE key=?",(key,)).fetchone()
                if row is None or (allowed is not None and row[0] not in allowed):
                    raise GuardianLedgerError(f"Guardian resource ledger metadata invalid: {key}")
                if key=="recovery_generation":
                    try:
                        if int(row[0])<0: raise ValueError()
                    except (TypeError,ValueError):
                        raise GuardianLedgerError("Guardian recovery generation metadata invalid")
            return True

    def quarantine_fence_active(self)->bool:
        """Read the durable fail-closed latch; unreadable state is an error, never clear."""
        with closing(self._connect()) as db:
            row=db.execute("SELECT value FROM guardian_meta WHERE key='quarantine_fenced'").fetchone()
            if row is None or row[0] not in {'0','1'}:
                raise GuardianLedgerError("durable quarantine fence state is missing or invalid")
            return row[0]=='1'

    def latch_quarantine_fence(self,reason:str)->None:
        """Durably latch Guardian-wide FENCED after OwnerStore quarantine failed."""
        if not isinstance(reason,str) or not reason.strip() or len(reason)>2048:
            raise ValueError("quarantine fence reason is invalid")
        now=self._now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur=db.execute("UPDATE guardian_meta SET value='1' WHERE key='quarantine_fenced'")
                if cur.rowcount!=1: raise GuardianLedgerError("durable quarantine fence latch row is missing")
                db.execute("INSERT INTO guardian_quarantine_fence_events(action,reason,audit_record_id,created_at) VALUES('LATCH',?,NULL,?)",(reason,now))
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def record_quarantine_recovery_audit(self,audit_record_id:str,evidence_sha256:str)->None:
        """Append a completed recovery-audit reference; the evidence digest is mandatory."""
        if not isinstance(audit_record_id,str) or not (16<=len(audit_record_id)<=256) or not audit_record_id.strip():
            raise ValueError("a non-empty durable audit record ID is required")
        if not isinstance(evidence_sha256,str) or not re.fullmatch(r"[0-9a-f]{64}",evidence_sha256):
            raise ValueError("recovery audit evidence must be a lowercase SHA-256 digest")
        now=self._now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row=db.execute("SELECT value FROM guardian_meta WHERE key='quarantine_fenced'").fetchone()
                if row is None or row[0]!='1':
                    raise GuardianLedgerError("recovery audit can be recorded only for an active quarantine fence")
                latest=db.execute("SELECT event_id FROM guardian_quarantine_fence_events WHERE action='LATCH' ORDER BY event_id DESC LIMIT 1").fetchone()
                if latest is None:
                    raise GuardianLedgerError("active quarantine fence has no durable LATCH event")
                db.execute("INSERT INTO guardian_quarantine_recovery_audits(audit_record_id,evidence_sha256,created_at,latch_event_id) VALUES(?,?,?,?)",
                           (audit_record_id,evidence_sha256,now,latest[0]))
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def clear_quarantine_fence_after_audit(self,audit_record_id:str)->None:
        """Clear only through an explicit audited recovery record; never during startup."""
        if not isinstance(audit_record_id,str) or not (16<=len(audit_record_id)<=256) or not audit_record_id.strip():
            raise ValueError("a non-empty durable audit record ID is required")
        now=self._now()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row=db.execute("SELECT value FROM guardian_meta WHERE key='quarantine_fenced'").fetchone()
                if row is None or row[0]!='1':
                    raise GuardianLedgerError("no active quarantine fence to clear")
                audit=db.execute("SELECT latch_event_id FROM guardian_quarantine_recovery_audits WHERE audit_record_id=?",(audit_record_id,)).fetchone()
                latest=db.execute("SELECT event_id FROM guardian_quarantine_fence_events WHERE action='LATCH' ORDER BY event_id DESC LIMIT 1").fetchone()
                if audit is None or latest is None or audit[0] is None or audit[0] != latest[0]:
                    raise GuardianLedgerError("matching durable recovery audit for the latest quarantine latch is required before clearing FENCED")
                db.execute("INSERT INTO guardian_quarantine_fence_events(action,reason,audit_record_id,created_at) VALUES('CLEAR_AFTER_AUDIT','explicit recovery and audit completed',?,?)",(audit_record_id,now))
                cur=db.execute("UPDATE guardian_meta SET value='0' WHERE key='quarantine_fenced' AND value='1'")
                if cur.rowcount!=1: raise GuardianLedgerError("quarantine fence clear CAS rejected")
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction: db.execute("ROLLBACK")
                raise

    def quarantine_fence_events(self)->tuple[tuple[Any,...],...]:
        with closing(self._connect()) as db:
            return tuple(db.execute("SELECT action,reason,audit_record_id,created_at FROM guardian_quarantine_fence_events ORDER BY event_id").fetchall())
