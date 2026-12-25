"""Human approval gate for file writes (default disabled, fail-closed).

Flow: agent submits a write request (target/content/summary) -> request
waits in a local SQLite approval queue with a diff preview -> a human
approves or rejects via tools/approvals.py -> only an approved,
unexpired, not-yet-executed request may execute, exactly once, and only
if the target file is unchanged since submission (base-hash check).
Pending/rejected/expired/executed requests never write. Every state
change is recorded in the write_audit table.

The gate is disabled unless constructed with enabled=True; the agent
loop registers the project.write_text tool only under an explicit
enable_write_approval flag, and the handler itself re-checks approval
state in the queue before writing.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .project_readonly_handlers import (
    _ALLOWED_TEXT_SUFFIXES, _FORBIDDEN, PROJECT_ROOT, ReadOnlyHandlerError,
)

MAX_WRITE_BYTES = 256 * 1024
MAX_DIFF_CHARS = 8_000
DEFAULT_TTL_SECONDS = 3600


class WriteApprovalError(PermissionError):
    """Safe refusal: disabled, unapproved, expired, stale or replayed."""


def _now(now: datetime | None) -> datetime:
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def validate_write_target(relative_path: str, *, root: Path) -> Path:
    """Resolve a write target inside root; parent must already exist."""
    if not isinstance(relative_path, str) or "\x00" in relative_path:
        raise WriteApprovalError("invalid relative path")
    if len(relative_path) > 512 or relative_path.startswith(("/", "\\")) \
            or ":" in relative_path:
        raise WriteApprovalError("absolute or oversized path is not allowed")
    parts = relative_path.replace("\\", "/").split("/")
    for part in parts:
        if (part in ("", ".", "..") or part.endswith((".", " "))
                or part.rstrip(" .").casefold() in _FORBIDDEN
                or part.startswith(".")):
            raise WriteApprovalError("path component is not allowed")
    if Path(parts[-1]).suffix.lower() not in _ALLOWED_TEXT_SUFFIXES:
        raise WriteApprovalError("file type is not allowed for approved writes")
    base = root.resolve(strict=True)
    parent = base.joinpath(*parts[:-1]) if len(parts) > 1 else base
    try:
        parent_resolved = parent.resolve(strict=True)
        parent_resolved.relative_to(base)
    except (OSError, ValueError):
        raise WriteApprovalError(
            "parent directory missing or escapes the project root") from None
    if not parent_resolved.is_dir() or parent.is_symlink():
        raise WriteApprovalError("parent is not a real directory")
    target = parent_resolved / parts[-1]
    if target.is_symlink():
        raise WriteApprovalError("symbolic link targets are not allowed")
    return target


class WriteApprovalGate:
    def __init__(self, *, root: str | Path = PROJECT_ROOT,
                 db_path: str | Path,
                 enabled: bool = False,
                 ttl_seconds: int = DEFAULT_TTL_SECONDS):
        if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 7 * 86400:
            raise ValueError("ttl_seconds must be from 60 to 604800")
        self.root = Path(root)
        self.db_path = str(db_path)
        self.enabled = enabled is True
        self.ttl_seconds = ttl_seconds
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS write_requests (
                    request_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    content TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    base_sha256 TEXT,
                    diff_preview TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    decided_by TEXT,
                    decided_at TEXT,
                    executed_at TEXT
                )""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS write_audit (
                    audit_id TEXT PRIMARY KEY,
                    at TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    event TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    detail TEXT NOT NULL
                )""")

    # -- internals -----------------------------------------------------
    def _require_enabled(self) -> None:
        if not self.enabled:
            raise WriteApprovalError(
                "write approval gate is disabled; writes are fail-closed")

    def _audit(self, db, request_id: str, event: str, actor: str,
               detail: str, stamp: datetime) -> None:
        db.execute(
            "INSERT INTO write_audit VALUES (?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), stamp.isoformat(), request_id, event,
             actor, detail[:500]))

    @staticmethod
    def _row_dict(row) -> dict:
        keys = ("request_id", "agent_id", "path", "summary",
                "content_sha256", "base_sha256", "diff_preview", "status",
                "created_at", "expires_at", "decided_by", "decided_at",
                "executed_at")
        return dict(zip(keys, row))

    _SELECT = ("SELECT request_id, agent_id, path, summary, content_sha256,"
               " base_sha256, diff_preview, status, created_at, expires_at,"
               " decided_by, decided_at, executed_at FROM write_requests")

    def _get_row(self, db, request_id: str):
        return db.execute(self._SELECT + " WHERE request_id=?",
                          (request_id,)).fetchone()

    # -- agent side ----------------------------------------------------
    def submit(self, *, agent_id: str, path: str, content: str,
               summary: str = "", now: datetime | None = None) -> dict:
        self._require_enabled()
        if not isinstance(agent_id, str) or not agent_id.strip():
            raise WriteApprovalError("trusted agent identity required")
        if not isinstance(content, str) \
                or len(content.encode("utf-8")) > MAX_WRITE_BYTES:
            raise WriteApprovalError("content missing or exceeds write limit")
        target = validate_write_target(path, root=self.root)
        old = ""
        base_sha = None
        if target.is_file():
            raw = target.read_bytes()
            if len(raw) > MAX_WRITE_BYTES:
                raise WriteApprovalError("existing file exceeds write limit")
            try:
                old = raw.decode("utf-8")
            except UnicodeError:
                raise WriteApprovalError(
                    "existing file is not UTF-8 text") from None
            base_sha = hashlib.sha256(raw).hexdigest()
        diff = "".join(difflib.unified_diff(
            old.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=f"a/{path}", tofile=f"b/{path}"))
        if len(diff) > MAX_DIFF_CHARS:
            diff = diff[:MAX_DIFF_CHARS] + "\n... (diff truncated)\n"
        stamp = _now(now)
        request_id = str(uuid.uuid4())
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO write_requests VALUES (?,?,?,?,?,?,?,?,"
                "'pending',?,?,NULL,NULL,NULL)",
                (request_id, agent_id, path, str(summary)[:500], content,
                 hashlib.sha256(content.encode("utf-8")).hexdigest(),
                 base_sha, diff, stamp.isoformat(),
                 (stamp + timedelta(seconds=self.ttl_seconds)).isoformat()))
            self._audit(db, request_id, "submitted", agent_id,
                        f"path={path}", stamp)
            db.commit()
            return self._row_dict(self._get_row(db, request_id))

    # -- human side ----------------------------------------------------
    def list_requests(self, status: str | None = None) -> list[dict]:
        with closing(sqlite3.connect(self.db_path)) as db:
            if status is None:
                rows = db.execute(self._SELECT + " ORDER BY created_at").fetchall()
            else:
                rows = db.execute(
                    self._SELECT + " WHERE status=? ORDER BY created_at",
                    (status,)).fetchall()
        return [self._row_dict(row) for row in rows]

    def get(self, request_id: str) -> dict | None:
        with closing(sqlite3.connect(self.db_path)) as db:
            row = self._get_row(db, request_id)
        return self._row_dict(row) if row else None

    def decide(self, request_id: str, *, approve: bool, decided_by: str,
               now: datetime | None = None) -> dict:
        self._require_enabled()
        stamp = _now(now)
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get_row(db, request_id)
            if row is None:
                db.rollback()
                raise WriteApprovalError("unknown write request")
            request = self._row_dict(row)
            if request["status"] != "pending":
                db.rollback()
                raise WriteApprovalError(
                    f"request already {request['status']}; decision refused")
            if stamp >= datetime.fromisoformat(request["expires_at"]):
                db.execute(
                    "UPDATE write_requests SET status='expired'"
                    " WHERE request_id=?", (request_id,))
                self._audit(db, request_id, "expired", decided_by,
                            "expired before decision", stamp)
                db.commit()
                raise WriteApprovalError("request expired; not approved")
            status = "approved" if approve else "rejected"
            db.execute(
                "UPDATE write_requests SET status=?, decided_by=?,"
                " decided_at=? WHERE request_id=? AND status='pending'",
                (status, decided_by, stamp.isoformat(), request_id))
            self._audit(db, request_id, status, decided_by,
                        f"path={request['path']}", stamp)
            db.commit()
            return self._row_dict(self._get_row(db, request_id))

    # -- execution (one-shot, approved only) ---------------------------
    def execute(self, request_id: str, *,
                now: datetime | None = None) -> dict:
        self._require_enabled()
        stamp = _now(now)
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT path, content, base_sha256, status, expires_at"
                " FROM write_requests WHERE request_id=?",
                (request_id,)).fetchone()
            if row is None:
                db.rollback()
                raise WriteApprovalError("unknown write request")
            path, content, base_sha, status, expires_at = row
            if status != "approved":
                self._audit(db, request_id, "execute_refused", "gate",
                            f"status={status}", stamp)
                db.commit()
                raise WriteApprovalError(
                    f"request is {status}, not approved; write refused")
            if stamp >= datetime.fromisoformat(expires_at):
                db.execute(
                    "UPDATE write_requests SET status='expired'"
                    " WHERE request_id=?", (request_id,))
                self._audit(db, request_id, "expired", "gate",
                            "expired before execution", stamp)
                db.commit()
                raise WriteApprovalError("approval expired; write refused")
            target = validate_write_target(path, root=self.root)
            current_sha = None
            if target.is_file():
                current_sha = hashlib.sha256(target.read_bytes()).hexdigest()
            if current_sha != base_sha:
                self._audit(db, request_id, "execute_refused", "gate",
                            "target changed since submission", stamp)
                db.commit()
                raise WriteApprovalError(
                    "target changed since submission; re-submit for approval")
            # Claim one-shot execution before writing.
            claimed = db.execute(
                "UPDATE write_requests SET status='executed', executed_at=?"
                " WHERE request_id=? AND status='approved'",
                (stamp.isoformat(), request_id)).rowcount
            if claimed != 1:
                db.rollback()
                raise WriteApprovalError("request already executed")
            self._audit(db, request_id, "executed", "gate",
                        f"path={path}", stamp)
            db.commit()
        # Atomic write: temp file in same directory + os.replace.
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent),
                                        prefix=".xg-write-")
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content.encode("utf-8"))
            os.replace(tmp_name, target)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return {"request_id": request_id, "path": path, "status": "executed",
                "content_sha256":
                    hashlib.sha256(content.encode("utf-8")).hexdigest()}


def execute_approved_write(arguments: dict) -> str:
    """Tool handler: executes only a human-approved queue request.

    Reachable only when the loop registers project.write_text under an
    explicit enable flag and a one-use ticket was issued; the queue
    state is re-checked here regardless.
    """
    if set(arguments) != {"request_id", "approval_db"}:
        raise ReadOnlyHandlerError("request_id and approval_db are required")
    db_relative = arguments["approval_db"]
    if not isinstance(db_relative, str) \
            or not db_relative.endswith(".sqlite3"):
        raise ReadOnlyHandlerError("approval_db must be a .sqlite3 path")
    parts = db_relative.replace("\\", "/").split("/")
    if any(part in ("", ".", "..") or part.startswith(".")
           or part.rstrip(" .").casefold() in _FORBIDDEN for part in parts) \
            or ":" in db_relative or db_relative.startswith(("/", "\\")):
        raise ReadOnlyHandlerError("approval_db escapes the project root")
    db_path = PROJECT_ROOT.joinpath(*parts)
    if not db_path.is_file():
        raise WriteApprovalError("approval queue does not exist")
    gate = WriteApprovalGate(root=PROJECT_ROOT, db_path=db_path, enabled=True)
    result = gate.execute(arguments["request_id"])
    return json.dumps(result, ensure_ascii=False, sort_keys=True)
