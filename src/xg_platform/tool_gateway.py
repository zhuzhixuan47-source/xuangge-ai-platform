"""Fail-closed tool gateway with Windows isolated Worker execution."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from .observability import AUDIT_CHAINS, chain_values, ensure_chain_columns
from .registry import Agent
from .isolated_worker import (
    HandlerRef, IsolatedWorkerExecutor, WorkerError, WorkerResult,
    WorkerTimeoutError,
)


class ToolDeniedError(PermissionError):
    pass


class ToolValidationError(ValueError):
    pass


class ToolAuditError(RuntimeError):
    pass


@dataclass(frozen=True)
class ToolSpec:
    tool_id: str
    description: str
    capability: str
    risk: str
    input_schema: Mapping[str, str]
    max_output_chars: int = 20_000
    timeout_seconds: int = 10

    def __post_init__(self) -> None:
        if not self.tool_id or not self.description or not self.capability:
            raise ValueError("tool identity, description and capability are required")
        if self.risk == "simulated":
            # Simulated tools mutate only a local virtual account; they
            # must never be a disguise for a real write/exchange tool.
            if not self.tool_id.startswith("paper.") \
                    or self.capability != "paper.trade":
                raise ValueError(
                    "simulated risk is reserved for paper.* tools "
                    "with paper.trade capability")
        elif self.risk == "write_approved":
            # Real writes only via the human approval queue, one-shot.
            if self.tool_id != "project.write_text" \
                    or self.capability != "project.write":
                raise ValueError(
                    "write_approved risk is reserved for "
                    "project.write_text with project.write capability")
        elif self.risk == "sandboxed":
            # Sandboxed execution only for code.run/test.run with their
            # dedicated capabilities; never a disguise for shell/write.
            if (self.tool_id, self.capability) not in (
                    ("code.run", "code.run"), ("test.run", "tests.run")):
                raise ValueError(
                    "sandboxed risk is reserved for code.run/test.run "
                    "with code.run/tests.run capability")
        elif self.risk != "read_only":
            raise ValueError("only read_only tools may be registered")
        if not 1 <= self.max_output_chars <= 100_000:
            raise ValueError("invalid output limit")
        if not 1 <= self.timeout_seconds <= 30:
            raise ValueError("invalid timeout")
        if not isinstance(self.input_schema, Mapping):
            raise ValueError("input_schema must be an object")
        schema = dict(self.input_schema)
        if any(not isinstance(k, str) or k.startswith("_")
               or v not in {"string", "integer", "boolean"}
               for k, v in schema.items()):
            raise ValueError("unsupported schema field or type")
        object.__setattr__(self, "input_schema", MappingProxyType(schema))


@dataclass(frozen=True)
class ToolApproval:
    ticket_id: str
    agent_id: str
    tool_id: str
    capability: str
    arguments_digest: str
    issued_at: str
    expires_at: str


@dataclass(frozen=True)
class ToolResult:
    tool_id: str
    status: str
    output: str
    audit_id: str


class ToolGateway:
    """Trusted registry + one-use approval + audit-first isolated execution."""

    def __init__(
        self,
        specs: tuple[ToolSpec, ...],
        handler_refs: Mapping[str, HandlerRef],
        audit_database: str | Path,
        *,
        agents: Mapping[str, Agent],
        import_root: str | Path | None = None,
        approval_ttl_seconds: int = 60,
        max_workers: int = 2,
        worker_executor: Any | None = None,
    ) -> None:
        if type(approval_ttl_seconds) is not int or not 1 <= approval_ttl_seconds <= 3600:
            raise ValueError("approval_ttl_seconds must be from 1 to 3600")
        specs_snapshot = {spec.tool_id: spec for spec in specs}
        if len(specs_snapshot) != len(specs):
            raise ValueError("duplicate tool IDs")
        if not isinstance(handler_refs, Mapping):
            raise ValueError("handler_refs must be a mapping")
        if set(handler_refs) - set(specs_snapshot):
            raise ValueError("handler registered for an unknown tool")
        if any(not isinstance(ref, HandlerRef) for ref in handler_refs.values()):
            raise ValueError("only trusted HandlerRef values may be registered")
        self._specs = MappingProxyType(specs_snapshot)
        self._handler_refs = MappingProxyType(dict(handler_refs))
        self._agents = self._validated_agent_snapshot(agents)
        self.audit_database = str(audit_database)
        self.approval_ttl_seconds = approval_ttl_seconds
        self._lock = threading.RLock()
        self._tickets: dict[str, ToolApproval] = {}
        root = Path(import_root).resolve(strict=True) if import_root is not None else Path(__file__).resolve().parents[2]
        worker_refs = {
            f"{ref.module}:{ref.function}": ref
            for ref in self._handler_refs.values()
        }
        self._tool_worker_ids = MappingProxyType({
            tool_id: f"{ref.module}:{ref.function}"
            for tool_id, ref in self._handler_refs.items()
        })
        if worker_executor is not None and (not worker_refs or not callable(getattr(worker_executor, "execute", None))):
            raise ValueError("an injected Worker executor requires registered handlers and an execute method")
        self._executor = worker_executor or (
            IsolatedWorkerExecutor(
                worker_refs, import_root=root, max_workers=max_workers
            ) if worker_refs else None
        )
        with closing(sqlite3.connect(
                self.audit_database, isolation_level=None,
                timeout=30)) as db:
            # 写事务串行化建表/加链列：多实例并发首次打开不竞态。
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS tool_audit (
                    audit_id TEXT PRIMARY KEY,
                    at TEXT NOT NULL,
                    finished_at TEXT,
                    agent_id TEXT NOT NULL,
                    tool_id TEXT NOT NULL,
                    capability TEXT NOT NULL,
                    arguments_digest TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output_chars INTEGER NOT NULL
                )
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(tool_audit)")}
            if "finished_at" not in columns:
                db.execute("ALTER TABLE tool_audit ADD COLUMN finished_at TEXT")
            ensure_chain_columns(db, "tool_audit",
                                 AUDIT_CHAINS["tool_audit"][1])
            db.commit()

    @staticmethod
    def _validated_agent_snapshot(agents: Mapping[str, Agent]) -> Mapping[str, Agent]:
        if not isinstance(agents, Mapping) or not agents:
            raise ValueError("a trusted agent registry is required")
        if any(not isinstance(agent, Agent) or key != agent.id
               for key, agent in agents.items()):
            raise ValueError("trusted registry entries must be Agent objects keyed by agent id")
        return MappingProxyType(dict(agents))

    @property
    def agents(self) -> Mapping[str, Agent]:
        return self._agents

    @property
    def specs(self) -> Mapping[str, ToolSpec]:
        return self._specs

    @property
    def handlers(self) -> Mapping[str, HandlerRef]:
        return self._handler_refs

    def _replace_agent_registry(self, agents: Mapping[str, Agent]) -> None:
        snapshot = self._validated_agent_snapshot(agents)
        with self._lock:
            self._agents = snapshot

    @staticmethod
    def _digest(arguments: dict[str, Any]) -> str:
        raw = json.dumps(
            arguments, sort_keys=True, separators=(",", ":"),
            ensure_ascii=False, allow_nan=False,
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _validate_arguments(spec: ToolSpec, arguments: dict[str, Any]) -> None:
        if not isinstance(arguments, dict) or set(arguments) != set(spec.input_schema):
            raise ToolValidationError("arguments do not match the exact tool schema")
        for key, kind in spec.input_schema.items():
            value = arguments[key]
            if kind == "string" and not isinstance(value, str):
                raise ToolValidationError(f"{key} must be a string")
            if kind == "integer" and type(value) is not int:
                raise ToolValidationError(f"{key} must be an integer")
            if kind == "boolean" and type(value) is not bool:
                raise ToolValidationError(f"{key} must be a boolean")
            if isinstance(value, str) and len(value) > 4096:
                raise ToolValidationError(f"{key} exceeds the input length limit")


    def _audit_denied(self, agent_id: str, tool_id: str,
                      capability: str, reason: str) -> None:
        """Best-effort denied row in the hash chain; never changes
        the denial outcome if the audit write itself fails."""
        try:
            audit_id = str(uuid.uuid4())
            stamp = datetime.now(timezone.utc).isoformat()
            digest = hashlib.sha256(
                f"denied:{reason}".encode()).hexdigest()
            with self._lock, closing(sqlite3.connect(
                    self.audit_database, isolation_level=None,
                    timeout=30)) as db:
                db.execute("BEGIN IMMEDIATE")
                seq, prev_hash, row_hash = chain_values(db, "tool_audit", {
                    "audit_id": audit_id, "at": stamp,
                    "agent_id": str(agent_id)[:128],
                    "tool_id": str(tool_id)[:128],
                    "capability": str(capability)[:128],
                    "arguments_digest": digest})
                db.execute(
                    """INSERT INTO tool_audit
                    (audit_id, at, finished_at, agent_id, tool_id,
                     capability, arguments_digest, status, output_chars,
                     chain_seq, prev_hash, row_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'denied', 0, ?, ?, ?)""",
                    (audit_id, stamp, stamp, str(agent_id)[:128],
                     str(tool_id)[:128], str(capability)[:128], digest,
                     seq, prev_hash, row_hash))
                db.commit()
        except Exception:
            pass

    def issue_approval(
        self, *, agent_id: str, tool_id: str, arguments: dict[str, Any],
        now: datetime | None = None,
    ) -> ToolApproval:
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ToolDeniedError("trusted agent identity required")
        agent = self._agents.get(agent_id)
        spec = self._specs.get(tool_id)
        if spec is None or agent is None:
            raise ToolDeniedError("unknown tool or trusted agent denied")
        if agent.enabled is not True or spec.capability not in agent.permissions:
            self._audit_denied(agent_id, tool_id, spec.capability,
                               "disabled_or_capability")
            raise ToolDeniedError("agent disabled or capability not granted")
        if agent.mode not in ("orchestrator", "specialist"):
            # Policy/auditor role never executes tools, even if a
            # capability was mis-granted in the registry.
            self._audit_denied(agent_id, tool_id, spec.capability,
                               "policy_mode_executor")
            raise ToolDeniedError("policy role cannot execute tools")
        if spec.risk not in ("read_only", "simulated", "write_approved",
                             "sandboxed"):
            raise ToolDeniedError("non-read-only tool denied")
        if tool_id not in self._handler_refs:
            raise ToolDeniedError("no trusted isolated handler is registered")
        self._validate_arguments(spec, arguments)
        stamp = now or datetime.now(timezone.utc)
        if stamp.tzinfo is None:
            raise ValueError("approval timestamp must be timezone-aware")
        stamp = stamp.astimezone(timezone.utc)
        ticket = ToolApproval(
            ticket_id=str(uuid.uuid4()), agent_id=agent_id, tool_id=tool_id,
            capability=spec.capability, arguments_digest=self._digest(arguments),
            issued_at=stamp.isoformat(),
            expires_at=(stamp + timedelta(seconds=self.approval_ttl_seconds)).isoformat(),
        )
        with self._lock:
            self._tickets[ticket.ticket_id] = ticket
        return ticket

    def invoke(
        self, approval: ToolApproval, *, agent_id: str,
        arguments: dict[str, Any], now: datetime | None = None,
    ) -> ToolResult:
        if not isinstance(approval, ToolApproval):
            raise ToolDeniedError("invalid approval ticket type")
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise ToolDeniedError("trusted agent identity required")
        spec = self._specs.get(approval.tool_id)
        agent = self._agents.get(agent_id)
        with self._lock:
            issued = self._tickets.pop(approval.ticket_id, None)
        stamp = now or datetime.now(timezone.utc)
        if stamp.tzinfo is None:
            raise ValueError("invocation timestamp must be timezone-aware")
        stamp = stamp.astimezone(timezone.utc)
        try:
            expires = datetime.fromisoformat(approval.expires_at)
        except (AttributeError, TypeError, ValueError):
            expires = datetime.min.replace(tzinfo=timezone.utc)
        if (issued != approval or spec is None or agent is None or agent.enabled is not True
                or agent.mode not in ("orchestrator", "specialist")
                or approval.agent_id != agent_id or approval.capability != spec.capability
                or spec.capability not in agent.permissions
                or approval.arguments_digest != self._digest(arguments)
                or stamp >= expires):
            raise ToolDeniedError("approval ticket invalid, expired, replayed or permission revoked")
        self._validate_arguments(spec, arguments)
        if self._executor is None or spec.tool_id not in self._handler_refs:
            raise ToolDeniedError("no trusted isolated handler is registered")

        audit_id = str(uuid.uuid4())
        started_at = stamp.isoformat()
        try:
            with self._lock, closing(sqlite3.connect(
                self.audit_database, isolation_level=None, timeout=30
            )) as db:
                # BEGIN IMMEDIATE 串行化链尾读取+插入：跨实例/跨进程
                # 并发不产生重复 chain_seq 或 prev_hash 分叉。
                db.execute("BEGIN IMMEDIATE")
                seq, prev_hash, row_hash = chain_values(db, "tool_audit", {
                    "audit_id": audit_id, "at": started_at,
                    "agent_id": agent_id, "tool_id": spec.tool_id,
                    "capability": spec.capability,
                    "arguments_digest": approval.arguments_digest})
                db.execute(
                    """INSERT INTO tool_audit
                    (audit_id, at, agent_id, tool_id, capability,
                     arguments_digest, status, output_chars,
                     chain_seq, prev_hash, row_hash)
                    VALUES (?, ?, ?, ?, ?, ?, 'started', 0, ?, ?, ?)""",
                    (audit_id, started_at, agent_id, spec.tool_id,
                     spec.capability, approval.arguments_digest,
                     seq, prev_hash, row_hash),
                )
                db.commit()
        except sqlite3.Error as exc:
            raise ToolAuditError("audit start write failed; Worker was not started") from exc

        output = ""
        try:
            result: WorkerResult = self._executor.execute(
                self._tool_worker_ids[spec.tool_id], dict(arguments),
                timeout_seconds=spec.timeout_seconds,
                max_output_chars=spec.max_output_chars,
            )
            output = result.output
            status = result.status
        except WorkerTimeoutError:
            status = "timeout_unknown"
        except WorkerError:
            status = "unknown"
        except Exception:
            status = "unknown"

        finished_at = datetime.now(timezone.utc).isoformat()
        try:
            with self._lock, closing(sqlite3.connect(
                self.audit_database, isolation_level=None, timeout=30
            )) as db:
                updated = db.execute(
                    """UPDATE tool_audit
                    SET finished_at=?, status=?, output_chars=?
                    WHERE audit_id=? AND status='started'""",
                    (finished_at, status, len(output), audit_id),
                ).rowcount
                if updated != 1:
                    raise ToolAuditError("audit completion state mismatch")
        except (sqlite3.Error, ToolAuditError) as exc:
            raise ToolAuditError("Worker outcome requires audit reconciliation") from exc
        return ToolResult(spec.tool_id, status, output, audit_id)

    def reconcile_started(
        self, *, older_than_seconds: int = 60, now: datetime | None = None,
    ) -> int:
        """Mark stale started rows unknown; never retries or infers execution success."""
        if type(older_than_seconds) is not int or not 35 <= older_than_seconds <= 86400:
            raise ValueError("older_than_seconds must be from 35 to 86400 (worker timeout plus cleanup margin)")
        stamp = now or datetime.now(timezone.utc)
        if stamp.tzinfo is None:
            raise ValueError("reconciliation timestamp must be timezone-aware")
        cutoff = (stamp.astimezone(timezone.utc) - timedelta(
            seconds=older_than_seconds
        )).isoformat()
        finished = stamp.astimezone(timezone.utc).isoformat()
        try:
            with self._lock, closing(sqlite3.connect(
                self.audit_database, isolation_level=None, timeout=30
            )) as db:
                db.execute("BEGIN IMMEDIATE")
                count = db.execute(
                    """UPDATE tool_audit SET status='unknown', finished_at=?
                    WHERE status='started' AND at<=?""",
                    (finished, cutoff),
                ).rowcount
                db.commit()
                return count
        except sqlite3.Error as exc:
            raise ToolAuditError("audit reconciliation failed") from exc
