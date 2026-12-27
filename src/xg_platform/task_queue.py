"""任务队列与异步执行（单步 tick worker、无常驻进程）。

任务先入队持久化到本地 SQLite，再由 worker 单步消费：每次 tick
原子认领优先级最高的一个 queued 任务执行（并发 tick/多进程不会
重复执行同一任务）。本模块不常驻、不联网、不启动 Listener/SCM；
执行本身由调用方注入 runner（对话服务走既有路由/安全门/ticket/
审计，队列不构成任何授权，写意图仍被拦截、审批门不变）。

状态机：queued -> running -> done / failed；queued -> cancelled。
running 任务不可取消（已在执行，结果未知不伪造）；worker 崩溃
遗留的 stale running 由 recover_stale 标记 failed 并告警，绝不
自动重放（与 Guardian UNKNOWN / 目标回收同一口径）。失败任务
自动进告警中心（platform_alerts，去重合并）。
"""
from __future__ import annotations

import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

QUEUE_STATUSES = ("queued", "running", "done", "failed", "cancelled")
PRIORITY_MIN, PRIORITY_MAX = -100, 100
MAX_QUEUED = 500
MAX_PAYLOAD_CHARS = 4000
MAX_OUTPUT_CHARS = 8000
_SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_:\-]{0,63}$")


def _aware(now: datetime | None) -> datetime:
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return moment


@dataclass(frozen=True)
class QueuedTask:
    queue_id: str
    title: str
    payload: str
    priority: int
    status: str
    source: str
    created_at: str
    updated_at: str
    claimed_at: str | None
    claimed_by: str | None
    finished_at: str | None
    attempts: int
    result_status: str | None
    summary: str
    output: str
    audit_id: str | None
    verdict: str | None
    available_at: str | None = None  # 延迟可用时刻（未来任务）

    def to_dict(self) -> dict:
        return {
            "queue_id": self.queue_id, "title": self.title,
            "payload": self.payload, "priority": self.priority,
            "status": self.status, "source": self.source,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "claimed_at": self.claimed_at,
            "claimed_by": self.claimed_by,
            "finished_at": self.finished_at,
            "attempts": self.attempts,
            "result_status": self.result_status,
            "summary": self.summary, "output": self.output,
            "audit_id": self.audit_id, "verdict": self.verdict,
            "available_at": self.available_at}


@dataclass(frozen=True)
class QueueOutcome:
    queue_id: str
    title: str
    status: str  # done / failed
    result_status: str | None
    summary: str
    audit_id: str | None
    verdict: str | None
    alert_created: bool


class TaskQueue:
    """SQLite 任务队列。``alert_store`` 可注入；默认同库 AlertStore。"""

    def __init__(self, db_path: str | Path, alert_store=None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._alert_store = alert_store
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS task_queue (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    queue_id TEXT NOT NULL UNIQUE,
                    title TEXT NOT NULL, payload TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'queued',
                    source TEXT NOT NULL DEFAULT 'cli',
                    idempotency_key TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    claimed_at TEXT, claimed_by TEXT, finished_at TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    result_status TEXT, summary TEXT NOT NULL DEFAULT '',
                    output TEXT NOT NULL DEFAULT '',
                    audit_id TEXT, verdict TEXT, available_at TEXT)""")
            columns = {r[1] for r in db.execute(
                "PRAGMA table_info(task_queue)")}
            if "available_at" not in columns:
                db.execute(
                    "ALTER TABLE task_queue ADD COLUMN available_at TEXT")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_task_queue_claim "
                "ON task_queue(status, priority DESC, seq ASC)")
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=30,
                             isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @property
    def alert_store(self):
        if self._alert_store is None:
            from .observability import AlertStore
            self._alert_store = AlertStore(self.db_path)
        return self._alert_store

    # ---------------------------------------------------------- 入队
    def submit(self, payload: str, *, title: str | None = None,
               priority: int = 0, source: str = "cli",
               idempotency_key: str | None = None,
               available_at: datetime | None = None,
               now: datetime | None = None) -> QueuedTask:
        moment = _aware(now)
        if not isinstance(payload, str) or not payload.strip():
            raise ValueError("task payload must not be empty")
        payload = payload.strip()
        if len(payload) > MAX_PAYLOAD_CHARS:
            raise ValueError("task payload exceeds size limit")
        if type(priority) is not int or not (
                PRIORITY_MIN <= priority <= PRIORITY_MAX):
            raise ValueError(
                f"priority must be within "
                f"[{PRIORITY_MIN}, {PRIORITY_MAX}]")
        if not isinstance(source, str) or not _SOURCE_RE.match(source):
            raise ValueError("source must be a lowercase slug")
        title = (title or payload[:60]).strip()
        if not title or len(title) > 120:
            raise ValueError("task title must be 1..120 chars")
        if idempotency_key is not None and (
                not isinstance(idempotency_key, str)
                or not idempotency_key.strip()
                or len(idempotency_key) > 128):
            raise ValueError("idempotency_key must be 1..128 chars")
        if available_at is not None:
            _aware(available_at)
            if available_at > moment + timedelta(days=366):
                raise ValueError(
                    "available_at must be within one year")
        stamp = moment.isoformat()
        queue_id = f"q-{uuid.uuid4().hex[:12]}"
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if idempotency_key:
                row = db.execute(
                    "SELECT * FROM task_queue WHERE idempotency_key=? "
                    "AND status IN ('queued','running') "
                    "ORDER BY seq DESC LIMIT 1",
                    (idempotency_key,)).fetchone()
                if row is not None:
                    db.commit()
                    return self._task(row)
            queued = db.execute(
                "SELECT COUNT(*) FROM task_queue WHERE status='queued'"
            ).fetchone()[0]
            if queued >= MAX_QUEUED:
                db.rollback()
                raise ValueError(
                    f"queue is full ({MAX_QUEUED} queued tasks)")
            db.execute(
                "INSERT INTO task_queue (queue_id, title, payload, "
                "priority, status, source, idempotency_key, "
                "created_at, updated_at, available_at) VALUES "
                "(?,?,?,?,'queued',?,?,?,?,?)",
                (queue_id, title, payload, priority, source,
                 idempotency_key, stamp, stamp,
                 available_at.isoformat() if available_at else None))
            db.commit()
        task = self.get(queue_id)
        assert task is not None
        return task

    # ---------------------------------------------------------- 查询
    @staticmethod
    def _task(row: sqlite3.Row) -> QueuedTask:
        return QueuedTask(
            queue_id=row["queue_id"], title=row["title"],
            payload=row["payload"], priority=row["priority"],
            status=row["status"], source=row["source"],
            created_at=row["created_at"], updated_at=row["updated_at"],
            claimed_at=row["claimed_at"], claimed_by=row["claimed_by"],
            finished_at=row["finished_at"], attempts=row["attempts"],
            result_status=row["result_status"], summary=row["summary"],
            output=row["output"], audit_id=row["audit_id"],
            verdict=row["verdict"],
            available_at=row["available_at"]
            if "available_at" in row.keys() else None)

    def get(self, queue_id: str) -> QueuedTask | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM task_queue WHERE queue_id=?",
                (queue_id,)).fetchone()
        return self._task(row) if row else None

    def list_tasks(self, *, status: str | None = None,
                   limit: int = 20) -> list[QueuedTask]:
        if status is not None and status not in QUEUE_STATUSES:
            raise ValueError(f"status must be one of {QUEUE_STATUSES}")
        if not 1 <= limit <= 200:
            raise ValueError("limit must be within [1, 200]")
        # 排队顺序视图：queued/running 在前（优先级高者先），
        # 其余按最近更新；同优先级 FIFO（seq 升序）。
        query = ("SELECT * FROM task_queue "
                 + ("WHERE status=? " if status else "")
                 + "ORDER BY CASE status WHEN 'running' THEN 0 "
                   "WHEN 'queued' THEN 1 ELSE 2 END, "
                   "priority DESC, seq ASC LIMIT ?")
        params = (status, limit) if status else (limit,)
        with closing(self._connect()) as db:
            rows = db.execute(query, params).fetchall()
        return [self._task(r) for r in rows]

    def counts(self) -> dict:
        result = {status: 0 for status in QUEUE_STATUSES}
        with closing(self._connect()) as db:
            for row in db.execute(
                    "SELECT status, COUNT(*) AS n FROM task_queue "
                    "GROUP BY status"):
                if row["status"] in result:
                    result[row["status"]] = row["n"]
        result["total"] = sum(result.values())
        return result

    # ---------------------------------------------------------- 取消
    def cancel(self, queue_id: str,
               now: datetime | None = None) -> QueuedTask:
        """仅 queued 可取消；running/终态拒绝，不伪造结果。"""
        stamp = _aware(now).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status FROM task_queue WHERE queue_id=?",
                (queue_id,)).fetchone()
            if row is None:
                db.rollback()
                raise ValueError(f"unknown queue_id: {queue_id}")
            if row["status"] != "queued":
                db.rollback()
                raise ValueError(
                    f"only queued tasks can be cancelled "
                    f"(current: {row['status']})")
            db.execute(
                "UPDATE task_queue SET status='cancelled', "
                "updated_at=?, finished_at=?, "
                "summary='已取消（未执行）' "
                "WHERE queue_id=? AND status='queued'",
                (stamp, stamp, queue_id))
            db.commit()
        task = self.get(queue_id)
        assert task is not None
        return task

    # ---------------------------------------------------------- worker
    def claim_next(self, worker_id: str,
                   now: datetime | None = None) -> QueuedTask | None:
        """原子认领优先级最高（同级 FIFO）的一个 queued 任务。"""
        if not isinstance(worker_id, str) or not worker_id.strip() \
                or len(worker_id) > 64:
            raise ValueError("worker_id must be 1..64 chars")
        stamp = _aware(now).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            # 延迟任务（available_at 在未来）不认领，到点才可消费；
            # 时刻在 Python 侧解析比较（防时区偏移字符串误判），
            # 坏 available_at 按不可用处理（fail-closed 不提前执行）。
            moment = _aware(now)
            row = None
            for candidate in db.execute(
                    "SELECT * FROM task_queue WHERE status='queued' "
                    "ORDER BY priority DESC, seq ASC LIMIT ?",
                    (MAX_QUEUED,)):
                raw = candidate["available_at"] \
                    if "available_at" in candidate.keys() else None
                if raw is None:
                    row = candidate
                    break
                try:
                    available = datetime.fromisoformat(str(raw))
                except ValueError:
                    continue
                if available.tzinfo is not None \
                        and available <= moment:
                    row = candidate
                    break
            if row is None:
                db.rollback()
                return None
            changed = db.execute(
                "UPDATE task_queue SET status='running', "
                "claimed_at=?, claimed_by=?, updated_at=?, "
                "attempts=attempts+1 "
                "WHERE queue_id=? AND status='queued'",
                (stamp, worker_id.strip(), stamp,
                 row["queue_id"])).rowcount
            if changed != 1:  # 理论上被写事务串行化挡住，仍 fail-closed
                db.rollback()
                return None
            db.commit()
        return self.get(row["queue_id"])

    def tick(self, runner: Callable[[QueuedTask], Any], *,
             worker_id: str = "worker",
             now: datetime | None = None) -> QueueOutcome | None:
        """单步消费：认领并执行一个任务后返回，不常驻。

        runner 返回带 status/summary/output/audit_id/verdict 的
        dict 或对象；status == 'completed' 记 done，其余与异常
        记 failed 并进告警中心。队列为空返回 None。
        """
        task = self.claim_next(worker_id, now=now)
        if task is None:
            return None
        try:
            result = runner(task)
        except Exception as exc:  # 执行异常必须落状态+告警，不吞
            result_status = "failed"
            summary = f"执行异常 {type(exc).__name__}: {exc}"[:500]
            output, audit_id, verdict = "", None, None
        else:
            def field(name, default=None):
                if isinstance(result, dict):
                    return result.get(name, default)
                return getattr(result, name, default)
            result_status = str(field("status", "failed") or "failed")
            summary = str(field("summary", "") or "")[:2000]
            output = str(field("output", "") or "")[:MAX_OUTPUT_CHARS]
            audit_id, verdict = field("audit_id"), field("verdict")
        status = "done" if result_status == "completed" else "failed"
        finished = _aware(now).isoformat() if now is not None \
            else datetime.now().astimezone().isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                "UPDATE task_queue SET status=?, result_status=?, "
                "summary=?, output=?, audit_id=?, verdict=?, "
                "finished_at=?, updated_at=? "
                "WHERE queue_id=? AND status='running' "
                "AND claimed_by=?",
                (status, result_status, summary, output, audit_id,
                 verdict, finished, finished, task.queue_id,
                 worker_id.strip())).rowcount
            db.commit()
        if changed != 1:
            # 认领已被回收等外部改动：不覆盖他人状态，如实上报。
            current = self.get(task.queue_id)
            return QueueOutcome(
                queue_id=task.queue_id, title=task.title,
                status=current.status if current else "failed",
                result_status=result_status,
                summary="完成回写被拒（认领已变更），未覆盖现状态",
                audit_id=audit_id, verdict=verdict,
                alert_created=False)
        alert_created = False
        if status == "failed":
            alert_created = self._raise_failure_alert(
                task, summary, now=now)
        return QueueOutcome(
            queue_id=task.queue_id, title=task.title, status=status,
            result_status=result_status, summary=summary,
            audit_id=audit_id, verdict=verdict,
            alert_created=alert_created)

    def _raise_failure_alert(self, task: QueuedTask, summary: str,
                             now: datetime | None = None) -> bool:
        try:
            self.alert_store.raise_alert(
                source="queue", category="task_failed",
                severity="warning",
                message=f"队列任务失败 {task.queue_id}「{task.title}」："
                        f"{summary[:300]}",
                dedupe_key=f"queue:{task.queue_id}", now=now)
            return True
        except Exception:
            return False  # 告警失败不拖垮主流程，任务状态已落库

    def recover_stale(self, *, stale_after_seconds: int = 3600,
                      now: datetime | None = None) -> list[QueuedTask]:
        """回收 worker 崩溃遗留的 stale running：标记 failed+告警，
        结果未知绝不自动重放；新鲜 running 一律不动。"""
        if type(stale_after_seconds) is not int \
                or stale_after_seconds < 60:
            raise ValueError("stale_after_seconds must be >= 60")
        moment = _aware(now)
        cutoff = moment - timedelta(seconds=stale_after_seconds)
        recovered: list[QueuedTask] = []
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT * FROM task_queue WHERE status='running'"
            ).fetchall()
            stale = []
            for row in rows:
                try:
                    claimed = datetime.fromisoformat(
                        row["claimed_at"] or "")
                except ValueError:
                    continue
                if claimed.tzinfo is None:
                    continue
                if claimed <= cutoff:
                    stale.append(row)
            stamp = moment.isoformat()
            for row in stale:
                db.execute(
                    "UPDATE task_queue SET status='failed', "
                    "result_status='interrupted', "
                    "summary='worker 中断回收：结果未知，未自动重放', "
                    "finished_at=?, updated_at=? "
                    "WHERE queue_id=? AND status='running'",
                    (stamp, stamp, row["queue_id"]))
            db.commit()
        for row in stale:
            task = self.get(row["queue_id"])
            if task is not None:
                recovered.append(task)
                self._raise_failure_alert(
                    task, "worker 中断回收（stale running），"
                          "结果未知，未自动重放", now=now)
        return recovered


def collect_queue(data_dir: str | Path) -> dict:
    """仪表盘/状态聚合：只读查询，缺失/损坏降级，不崩溃不建表。"""
    empty = {"available": False, "counts": {
                 s: 0 for s in QUEUE_STATUSES} | {"total": 0},
             "tasks": []}
    db_path = Path(data_dir) / "agent_state.sqlite3"
    if not db_path.exists():
        return empty
    try:
        with closing(sqlite3.connect(
                Path(db_path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            counts = {s: 0 for s in QUEUE_STATUSES}
            for row in db.execute(
                    "SELECT status, COUNT(*) AS n FROM task_queue "
                    "GROUP BY status"):
                if row["status"] in counts:
                    counts[row["status"]] = row["n"]
            counts["total"] = sum(counts.values())
            rows = db.execute(
                "SELECT * FROM task_queue ORDER BY CASE status "
                "WHEN 'running' THEN 0 WHEN 'queued' THEN 1 "
                "ELSE 2 END, priority DESC, seq ASC LIMIT 10"
            ).fetchall()
        return {"available": True, "counts": counts,
                "tasks": [TaskQueue._task(r).to_dict() for r in rows]}
    except Exception as exc:
        return empty | {"error": type(exc).__name__}
