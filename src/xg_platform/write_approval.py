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

Scoped always-allow (Cameron, 2026-12-25): an AutoApprovePolicy may
auto-approve submissions inside a narrow scope (project-local text
files under a size cap, never hidden/forbidden/.env/secrets/symlink)
subject to a rate limit. Code default is OFF; enabling is via
config/write_policy.json. Out-of-scope or over-rate requests stay
pending for human approval. Every auto decision is audited.

Hard scope floor (security audit A): auto-approve never covers code
or state files regardless of configured denied_prefixes -- no ``.py``
suffix, nothing under src/ tools/ tests/ skills/ plugins/ config/,
and under data/ only ``data/reports/*.md``. Scope is judged
case-insensitively on the resolved project-relative path, so
``Config/...`` cannot alias past the check on case-insensitive
filesystems. Ordinary docs/*.md and root-level text stay in scope.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import uuid
from dataclasses import dataclass, field
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .observability import AUDIT_CHAINS, chain_values, ensure_chain_columns
from .project_readonly_handlers import (
    _ALLOWED_TEXT_SUFFIXES, _FORBIDDEN, PROJECT_ROOT, ReadOnlyHandlerError,
    _is_secret_component,
)

MAX_WRITE_BYTES = 256 * 1024
MAX_DIFF_CHARS = 8_000
DEFAULT_TTL_SECONDS = 3600
AUTO_APPROVE_ACTOR = "auto-approve-policy"
# Directories never auto-approved (human decision still possible).
# This is a hard floor: configured denied_prefixes can only add to it,
# never shrink it (a stale config listing only "config/" must not
# re-open src/ or tests/).
AUTO_DENIED_PREFIXES = (
    "config/", "src/", "tools/", "tests/", "skills/", "plugins/",
    "pipelines/",
)
_AUTO_DENIED_TOP_LEVEL = frozenset(
    prefix[:-1] for prefix in AUTO_DENIED_PREFIXES)
# The only auto-approvable shape under data/ (state files stay human).
_AUTO_DATA_REPORT_PARTS = 3  # data/reports/<name>.md


@dataclass(frozen=True)
class AutoApprovePolicy:
    """Scoped always-allow for agent file writes. Default: OFF."""

    enabled: bool = False
    max_bytes: int = 64 * 1024
    rate_limit: int = 20
    rate_window_seconds: int = 3600
    denied_prefixes: tuple = field(default=AUTO_DENIED_PREFIXES)

    def __post_init__(self):
        if type(self.enabled) is not bool:
            raise ValueError("auto_approve enabled must be bool")
        if type(self.max_bytes) is not int \
                or not 1 <= self.max_bytes <= MAX_WRITE_BYTES:
            raise ValueError("auto_approve max_bytes out of range")
        if type(self.rate_limit) is not int \
                or not 1 <= self.rate_limit <= 1000:
            raise ValueError("auto_approve rate_limit out of range")
        if type(self.rate_window_seconds) is not int \
                or not 60 <= self.rate_window_seconds <= 86400:
            raise ValueError("auto_approve rate_window_seconds out of range")
        prefixes = tuple(self.denied_prefixes)
        normalized_prefixes = []
        for prefix in prefixes:
            if not isinstance(prefix, str) or not prefix.endswith("/") \
                    or prefix.startswith(("/", ".")) or ".." in prefix \
                    or "\\" in prefix or ":" in prefix:
                raise ValueError("auto_approve denied_prefixes invalid")
            normalized_prefixes.append(prefix.casefold())
        object.__setattr__(
            self, "denied_prefixes", tuple(normalized_prefixes))

    def scope_reason(self, path: str, content_bytes: int) -> str | None:
        """None if in auto scope, else why it needs a human.

        ``path`` should be the resolved project-relative path (submit
        passes exactly that); the check itself is case-insensitive and
        component-based so ``Config/x.json``, ``SRC/x.md`` or
        ``data\\state.json`` cannot slip past on any filesystem.
        """
        if content_bytes > self.max_bytes:
            return (f"content {content_bytes}B exceeds auto limit "
                    f"{self.max_bytes}B")
        if not isinstance(path, str) or not path:
            return "path requires human approval"
        parts = [part for part in
                 path.replace("\\", "/").split("/") if part not in ("", ".")]
        if not parts or ".." in parts:
            return "path requires human approval"
        folded = [part.rstrip(" .").casefold() for part in parts]
        normalized = "/".join(folded)
        if folded[-1].endswith(".py"):
            return "code files (.py) require human approval"
        if any(_is_secret_component(part) for part in parts):
            return "secret-like paths require human approval"
        if folded[0] in _AUTO_DENIED_TOP_LEVEL:
            return (f"path under {folded[0]}/ requires human approval")
        if folded[0] == "data":
            if not (len(folded) == _AUTO_DATA_REPORT_PARTS
                    and folded[1] == "reports"
                    and folded[2].endswith(".md")):
                return ("only data/reports/*.md is auto-approved under "
                        "data/; state files require human approval")
        for prefix in self.denied_prefixes:
            if normalized.startswith(prefix):
                return f"path under {prefix} requires human approval"
        return None

    def to_dict(self) -> dict:
        return {"enabled": self.enabled, "max_bytes": self.max_bytes,
                "rate_limit": self.rate_limit,
                "rate_window_seconds": self.rate_window_seconds,
                "denied_prefixes": list(self.denied_prefixes)}


def load_write_policy(config_path: str | Path) -> AutoApprovePolicy:
    """Load policy from JSON config; missing file = OFF (fail-closed).

    Malformed config raises instead of silently enabling anything.
    """
    path = Path(config_path)
    if not path.is_file():
        return AutoApprovePolicy()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WriteApprovalError(f"write policy config unreadable: {exc}") from None
    if not isinstance(data, dict) or set(data) - {"auto_approve"}:
        raise WriteApprovalError("write policy config shape invalid")
    section = data.get("auto_approve", {})
    if not isinstance(section, dict) or set(section) - {
            "enabled", "max_bytes", "rate_limit",
            "rate_window_seconds", "denied_prefixes"}:
        raise WriteApprovalError("auto_approve config shape invalid")
    try:
        return AutoApprovePolicy(**section)
    except (TypeError, ValueError) as exc:
        raise WriteApprovalError(f"auto_approve config invalid: {exc}") from None


def save_write_policy(config_path: str | Path,
                      policy: AutoApprovePolicy) -> None:
    """Persist policy (one-click on/off via approvals CLI)."""
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"auto_approve": policy.to_dict()},
                         ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent),
                                    prefix=".xg-policy-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class WriteApprovalError(PermissionError):
    """Safe refusal: disabled, unapproved, expired, stale or replayed."""


def _now(now: datetime | None) -> datetime:
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return stamp.astimezone(timezone.utc)


def _is_link_or_reparse(path: Path) -> bool:
    """Symlink/junction/reparse-point check via lstat (no follow)."""
    try:
        info = path.lstat()
    except OSError:
        return False
    attrs = getattr(info, "st_file_attributes", 0)
    if stat.S_ISLNK(info.st_mode) or attrs & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(is_junction and is_junction())


def validate_write_target(relative_path: str, *, root: Path) -> Path:
    """Resolve a write target inside root; parent must already exist.

    Every ancestor component below root is checked for
    symlink/junction/reparse (R8 H2): checking only the direct
    parent let ``docs`` -> ``config`` alias an approved
    ``docs/sub/note.md`` write into ``config/sub/``.
    """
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
    # Ancestor-by-ancestor link/junction/reparse refusal. The
    # root itself is operator-configured and trusted; every
    # component below it must be a real directory.
    ancestor = base
    for part in parts[:-1]:
        ancestor = ancestor / part
        if _is_link_or_reparse(ancestor):
            raise WriteApprovalError(
                "ancestor directory is a link/junction/reparse "
                "point; aliased write targets are not allowed")
    parent = base.joinpath(*parts[:-1]) if len(parts) > 1 else base
    try:
        parent_resolved = parent.resolve(strict=True)
        parent_resolved.relative_to(base)
    except (OSError, ValueError):
        raise WriteApprovalError(
            "parent directory missing or escapes the project root") from None
    if not parent_resolved.is_dir() or _is_link_or_reparse(parent):
        raise WriteApprovalError("parent is not a real directory")
    target = parent_resolved / parts[-1]
    if _is_link_or_reparse(target):
        raise WriteApprovalError("symbolic link targets are not allowed")
    return target


class WriteApprovalGate:
    def __init__(self, *, root: str | Path = PROJECT_ROOT,
                 db_path: str | Path,
                 enabled: bool = False,
                 ttl_seconds: int = DEFAULT_TTL_SECONDS,
                 auto_approve: AutoApprovePolicy | None = None):
        if type(ttl_seconds) is not int or not 60 <= ttl_seconds <= 7 * 86400:
            raise ValueError("ttl_seconds must be from 60 to 604800")
        self.root = Path(root)
        self.db_path = str(db_path)
        self.enabled = enabled is True
        self.ttl_seconds = ttl_seconds
        self.auto_approve = auto_approve or AutoApprovePolicy()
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
            ensure_chain_columns(db, "write_audit",
                                 AUDIT_CHAINS["write_audit"][1])

    # -- internals -----------------------------------------------------
    def _require_enabled(self) -> None:
        if not self.enabled:
            raise WriteApprovalError(
                "write approval gate is disabled; writes are fail-closed")

    @classmethod
    def from_config(cls, *, root: str | Path, db_path: str | Path,
                    config_path: str | Path,
                    ttl_seconds: int = DEFAULT_TTL_SECONDS):
        """Gate with policy from config file (missing file = OFF)."""
        return cls(root=root, db_path=db_path, enabled=True,
                   ttl_seconds=ttl_seconds,
                   auto_approve=load_write_policy(config_path))

    def policy_status(self) -> dict:
        status = self.auto_approve.to_dict()
        status["gate_enabled"] = self.enabled
        return status

    def set_auto_approve(self, enabled: bool) -> dict:
        """Runtime one-click toggle back to human mode (not persisted)."""
        policy = self.auto_approve
        self.auto_approve = AutoApprovePolicy(
            enabled=enabled is True, max_bytes=policy.max_bytes,
            rate_limit=policy.rate_limit,
            rate_window_seconds=policy.rate_window_seconds,
            denied_prefixes=policy.denied_prefixes)
        return self.policy_status()

    def audit_trail(self, request_id: str) -> list[dict]:
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute(
                "SELECT at, event, actor, detail FROM write_audit"
                " WHERE request_id=? ORDER BY at, rowid",
                (request_id,)).fetchall()
        return [{"at": r[0], "event": r[1], "actor": r[2],
                 "detail": r[3]} for r in rows]

    def _audit(self, db, request_id: str, event: str, actor: str,
               detail: str, stamp: datetime) -> None:
        audit_id = str(uuid.uuid4())
        detail = detail[:500]
        seq, prev_hash, row_hash = chain_values(db, "write_audit", {
            "audit_id": audit_id, "at": stamp.isoformat(),
            "request_id": request_id, "event": event,
            "actor": actor, "detail": detail})
        db.execute(
            "INSERT INTO write_audit (audit_id, at, request_id, event,"
            " actor, detail, chain_seq, prev_hash, row_hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (audit_id, stamp.isoformat(), request_id, event,
             actor, detail, seq, prev_hash, row_hash))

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
        full_diff_sha = hashlib.sha256(diff.encode("utf-8")).hexdigest()
        if len(diff) > MAX_DIFF_CHARS:
            half = MAX_DIFF_CHARS // 2
            diff = (diff[:half]
                    + f"\n... (diff truncated: showing head+tail of "
                      f"{len(diff)} chars / {diff.count(chr(10))} lines; "
                      f"full diff_sha256={full_diff_sha}) ...\n"
                    + diff[-half:])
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
            policy = self.auto_approve
            if policy.enabled:
                # Judge scope on the resolved project-relative path,
                # not the caller-supplied spelling (case/alias safe).
                try:
                    resolved_relative = target.relative_to(
                        self.root.resolve(strict=True)).as_posix()
                except (OSError, ValueError):
                    resolved_relative = path
                reason = policy.scope_reason(
                    resolved_relative, len(content.encode("utf-8")))
                if reason is None:
                    window_start = (stamp - timedelta(
                        seconds=policy.rate_window_seconds)).isoformat()
                    recent = db.execute(
                        "SELECT COUNT(*) FROM write_audit"
                        " WHERE event='auto_approved' AND at>=?",
                        (window_start,)).fetchone()[0]
                    if recent >= policy.rate_limit:
                        reason = (f"rate limit {policy.rate_limit}/"
                                  f"{policy.rate_window_seconds}s reached")
                if reason is None:
                    db.execute(
                        "UPDATE write_requests SET status='approved',"
                        " decided_by=?, decided_at=? WHERE request_id=?"
                        " AND status='pending'",
                        (AUTO_APPROVE_ACTOR, stamp.isoformat(), request_id))
                    self._audit(
                        db, request_id, "auto_approved", AUTO_APPROVE_ACTOR,
                        f"path={path} content_sha256="
                        f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}"
                        f" diff_sha256={full_diff_sha}",
                        stamp)
                else:
                    self._audit(db, request_id, "auto_approve_skipped",
                                AUTO_APPROVE_ACTOR,
                                f"path={path} reason={reason}", stamp)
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
               now: datetime | None = None,
               expected_content_sha256: str | None = None) -> dict:
        self._require_enabled()
        stamp = _now(now)
        with closing(sqlite3.connect(self.db_path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get_row(db, request_id)
            if row is None:
                db.rollback()
                raise WriteApprovalError("unknown write request")
            request = self._row_dict(row)
            if expected_content_sha256 is not None and (
                    not isinstance(expected_content_sha256, str)
                    or expected_content_sha256
                    != request["content_sha256"]):
                self._audit(db, request_id, "decide_refused", decided_by,
                            "content_sha256 mismatch with reviewed "
                            "content", stamp)
                db.commit()
                raise WriteApprovalError(
                    "content changed since review; decision refused, "
                    "re-review the diff")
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
                "SELECT path, content, content_sha256, base_sha256,"
                " status, expires_at"
                " FROM write_requests WHERE request_id=?",
                (request_id,)).fetchone()
            if row is None:
                db.rollback()
                raise WriteApprovalError("unknown write request")
            (path, content, content_sha, base_sha,
             status, expires_at) = row
            # The approved bytes are pinned by hash: a queue row whose
            # content was tampered with after approval (or whose hash
            # column was forged) must never execute.
            actual_sha = hashlib.sha256(
                content.encode("utf-8")).hexdigest() \
                if isinstance(content, str) else ""
            if not isinstance(content_sha, str) \
                    or actual_sha != content_sha:
                self._audit(db, request_id, "execute_refused", "gate",
                            "content_sha256 mismatch", stamp)
                db.commit()
                raise WriteApprovalError(
                    "content hash mismatch; write refused")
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
            try:
                target = validate_write_target(path, root=self.root)
                # Resolved-path identity recheck (R8 H2): the file
                # about to be written must be exactly the submitted
                # project-relative path (case-insensitive compare
                # for Windows), not an alias into e.g. config/ via
                # a junction, short name or other redirection that
                # appeared after approval.
                resolved_relative = target.relative_to(
                    self.root.resolve(strict=True)).as_posix()
                submitted = "/".join(
                    path.replace("\\", "/").split("/"))
                if resolved_relative.casefold() \
                        != submitted.casefold():
                    raise WriteApprovalError(
                        "resolved target differs from submitted "
                        "path; aliased write refused")
            except WriteApprovalError:
                self._audit(db, request_id, "execute_refused", "gate",
                            f"path={path} target validation/alias "
                            f"check failed", stamp)
                db.commit()
                raise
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
                "UPDATE write_requests SET status='executing'"
                " WHERE request_id=? AND status='approved'",
                (request_id,)).rowcount
            if claimed != 1:
                db.rollback()
                raise WriteApprovalError("request already executed")
            self._audit(db, request_id, "execute_started", "gate",
                        f"path={path} content_sha256="
                        f"{hashlib.sha256(content.encode('utf-8')).hexdigest()}",
                        stamp)
            db.commit()
        # Atomic write: temp file in same directory + os.replace.
        # Terminal state is recorded only after the bytes are on disk
        # and re-read hash matches; failure -> execute_failed (never
        # a false "executed", never auto-retried).
        try:
            # Re-validate immediately before writing (narrows TOCTOU).
            target = validate_write_target(path, root=self.root)
            fd, tmp_name = tempfile.mkstemp(dir=str(target.parent),
                                            prefix=".xg-write-")
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(content.encode("utf-8"))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp_name, target)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            if hashlib.sha256(target.read_bytes()).hexdigest() \
                    != content_sha:
                raise WriteApprovalError(
                    "post-write hash mismatch; write not confirmed")
        except BaseException as exc:
            with closing(sqlite3.connect(
                    self.db_path, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE write_requests SET status='execute_failed'"
                    " WHERE request_id=? AND status='executing'",
                    (request_id,))
                self._audit(db, request_id, "execute_failed", "gate",
                            f"path={path} error={type(exc).__name__}",
                            _now(now))
                db.commit()
            raise
        with closing(sqlite3.connect(
                self.db_path, isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            done = db.execute(
                "UPDATE write_requests SET status='executed',"
                " executed_at=? WHERE request_id=?"
                " AND status='executing'",
                (_now(now).isoformat(), request_id)).rowcount
            if done != 1:
                db.rollback()
                raise WriteApprovalError(
                    "execution state changed; outcome unknown")
            self._audit(db, request_id, "executed", "gate",
                        f"path={path} content_sha256={content_sha}",
                        _now(now))
            db.commit()
        return {"request_id": request_id, "path": path, "status": "executed",
                "content_sha256":
                    hashlib.sha256(content.encode("utf-8")).hexdigest()}


# The one canonical approval queue the tool handler may open. Any
# other sqlite file (a planted fake queue, another subsystem's DB, a
# symlink/junction escape) is refused: the agent must not be able to
# point execution at a queue it fabricated approvals in.
APPROVAL_DB_RELATIVE = "data/approvals.sqlite3"


def _canonical_approval_db(db_relative: object) -> Path:
    if not isinstance(db_relative, str):
        raise ReadOnlyHandlerError("approval_db must be a string path")
    parts = db_relative.replace("\\", "/").split("/")
    if [part.casefold() for part in parts] != ["data", "approvals.sqlite3"]:
        raise ReadOnlyHandlerError(
            "approval_db must be the canonical "
            f"{APPROVAL_DB_RELATIVE} queue")
    root = PROJECT_ROOT.resolve(strict=True)
    data_dir = root / "data"
    db_path = data_dir / "approvals.sqlite3"
    # Neither component may be a symlink/junction/reparse point, and
    # the resolved file must be exactly the canonical location.
    for component in (data_dir, db_path):
        try:
            info = component.lstat()
        except OSError:
            raise WriteApprovalError(
                "approval queue does not exist") from None
        attrs = getattr(info, "st_file_attributes", 0)
        if stat.S_ISLNK(info.st_mode) or attrs & getattr(
                stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise ReadOnlyHandlerError(
                "approval_db symlink/reparse escape refused")
    if not db_path.is_file() or db_path.resolve(strict=True) != db_path:
        raise ReadOnlyHandlerError(
            "approval_db does not resolve to the canonical queue")
    return db_path


def execute_approved_write(arguments: dict) -> str:
    """Tool handler: executes only a human-approved queue request.

    Reachable only when the loop registers project.write_text under an
    explicit enable flag and a one-use ticket was issued; the queue
    state is re-checked here regardless. ``approval_db`` is pinned to
    the canonical ``data/approvals.sqlite3`` queue.
    """
    if set(arguments) != {"request_id", "approval_db"}:
        raise ReadOnlyHandlerError("request_id and approval_db are required")
    db_path = _canonical_approval_db(arguments["approval_db"])
    gate = WriteApprovalGate(root=PROJECT_ROOT, db_path=db_path, enabled=True)
    result = gate.execute(arguments["request_id"])
    return json.dumps(result, ensure_ascii=False, sort_keys=True)
