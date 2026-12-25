"""本地定时任务调度（单步 tick、无常驻进程、只读巡检）。

调度定义、执行记录与失败告警都落本地 SQLite。调度器本身不常驻：
由用户手动或外部计划任务周期性运行 ``tools/agent_scheduler.py tick
--once`` 推进一格。任务工具限只读 allowlist，写/OKX/模拟交易工具
在定义阶段即拒绝；到期执行仍走复合智能体服务（ticket/审计/记忆），
本模块不联网、不启动 Listener/SCM。
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .readonly_agent_loop import READONLY_TOOL_IDS

SCHEDULE_INTERVAL = "interval"
SCHEDULE_DAILY = "daily"
MIN_INTERVAL_SECONDS = 60
MAX_INTERVAL_SECONDS = 30 * 86400
_DAILY_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_JOB_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _aware(now: datetime | None) -> datetime:
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return moment


def next_daily_run(daily_time: str, *, after: datetime) -> datetime:
    """下一次每日时刻（严格晚于 after，使用 after 的时区）。"""
    match = _DAILY_RE.match(daily_time or "")
    if not match:
        raise ValueError("daily_time must be HH:MM (24h)")
    after = _aware(after)
    candidate = datetime.combine(
        after.date(),
        time(int(match.group(1)), int(match.group(2))),
        tzinfo=after.tzinfo)
    if candidate <= after:
        candidate += timedelta(days=1)
    return candidate


@dataclass(frozen=True)
class ScheduledJob:
    job_id: str
    name: str
    schedule_type: str
    interval_seconds: int | None
    daily_time: str | None
    goal: str
    tool_id: str
    arguments: dict[str, Any]
    enabled: bool
    created_at: str
    last_run_at: str | None
    next_run_at: str
    last_status: str | None


@dataclass(frozen=True)
class ScheduledRun:
    run_id: str
    job_id: str
    started_at: str
    finished_at: str | None
    status: str
    summary: str
    audit_id: str | None
    verdict: str | None


@dataclass(frozen=True)
class TickOutcome:
    job_id: str
    name: str
    status: str
    summary: str
    audit_id: str | None
    verdict: str | None
    next_run_at: str
    alert_created: bool


class AgentScheduler:
    """SQLite 定时任务表 + 单步 tick。

    ``runner(job)`` 由调用方注入，返回带 status/summary/audit_id/
    verdict 属性或同名字段 dict 的结果；抛异常视为失败并产生告警。
    """

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scheduled_jobs (
                    job_id TEXT PRIMARY KEY, name TEXT NOT NULL,
                    schedule_type TEXT NOT NULL,
                    interval_seconds INTEGER, daily_time TEXT,
                    goal TEXT NOT NULL, tool_id TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL, last_run_at TEXT,
                    next_run_at TEXT NOT NULL, last_status TEXT);
                CREATE TABLE IF NOT EXISTS scheduled_runs (
                    run_id TEXT PRIMARY KEY, job_id TEXT NOT NULL,
                    started_at TEXT NOT NULL, finished_at TEXT,
                    status TEXT NOT NULL, summary TEXT NOT NULL,
                    audit_id TEXT, verdict TEXT);
                CREATE TABLE IF NOT EXISTS scheduler_alerts (
                    alert_id TEXT PRIMARY KEY, at TEXT NOT NULL,
                    job_id TEXT NOT NULL, run_id TEXT,
                    severity TEXT NOT NULL, message TEXT NOT NULL,
                    acknowledged INTEGER NOT NULL DEFAULT 0);
            """)
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10,
                             isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    # ---------------------------------------------------------- 定义
    def add_job(self, *, name: str, goal: str, tool_id: str,
                arguments: dict[str, Any] | None = None,
                interval_seconds: int | None = None,
                daily_time: str | None = None,
                job_id: str | None = None, enabled: bool = True,
                run_immediately: bool = False,
                now: datetime | None = None) -> ScheduledJob:
        moment = _aware(now)
        if not isinstance(name, str) or not name.strip() \
                or len(name) > 120:
            raise ValueError("job name must be 1..120 chars")
        if not isinstance(goal, str) or not goal.strip() \
                or len(goal) > 1000:
            raise ValueError("job goal must be 1..1000 chars")
        if tool_id not in READONLY_TOOL_IDS:
            raise ValueError(
                "scheduled jobs are read-only inspection only; "
                f"tool {tool_id!r} is not allowlisted")
        arguments = dict(arguments or {})
        encoded = json.dumps(arguments, ensure_ascii=False)
        if len(encoded) > 4000:
            raise ValueError("job arguments exceed size limit")
        if (interval_seconds is None) == (daily_time is None):
            raise ValueError(
                "exactly one of interval_seconds/daily_time is required")
        if interval_seconds is not None:
            if type(interval_seconds) is not int or not (
                    MIN_INTERVAL_SECONDS <= interval_seconds
                    <= MAX_INTERVAL_SECONDS):
                raise ValueError(
                    f"interval_seconds must be within "
                    f"[{MIN_INTERVAL_SECONDS}, {MAX_INTERVAL_SECONDS}]")
            schedule_type = SCHEDULE_INTERVAL
            next_run = moment + timedelta(seconds=interval_seconds)
        else:
            schedule_type = SCHEDULE_DAILY
            next_run = next_daily_run(daily_time or "", after=moment)
        if run_immediately:
            next_run = moment
        job_id = job_id or f"job-{uuid.uuid4().hex[:12]}"
        if not _JOB_ID_RE.match(job_id):
            raise ValueError("job_id must be lowercase slug")
        with closing(self._connect()) as db:
            try:
                db.execute(
                    "INSERT INTO scheduled_jobs VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (job_id, name.strip(), schedule_type, interval_seconds,
                     daily_time, goal.strip(), tool_id, encoded,
                     1 if enabled else 0, moment.isoformat(), None,
                     next_run.isoformat(), None))
            except sqlite3.IntegrityError:
                raise ValueError(f"duplicate job_id: {job_id}") from None
        job = self.get_job(job_id)
        assert job is not None
        return job

    @staticmethod
    def _job(row: sqlite3.Row) -> ScheduledJob:
        return ScheduledJob(
            job_id=row["job_id"], name=row["name"],
            schedule_type=row["schedule_type"],
            interval_seconds=row["interval_seconds"],
            daily_time=row["daily_time"], goal=row["goal"],
            tool_id=row["tool_id"],
            arguments=json.loads(row["arguments_json"]),
            enabled=bool(row["enabled"]), created_at=row["created_at"],
            last_run_at=row["last_run_at"],
            next_run_at=row["next_run_at"],
            last_status=row["last_status"])

    def get_job(self, job_id: str) -> ScheduledJob | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM scheduled_jobs WHERE job_id=?",
                (job_id,)).fetchone()
        return self._job(row) if row else None

    def list_jobs(self) -> list[ScheduledJob]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM scheduled_jobs ORDER BY next_run_at, job_id"
            ).fetchall()
        return [self._job(r) for r in rows]

    def set_enabled(self, job_id: str, enabled: bool) -> ScheduledJob:
        with closing(self._connect()) as db:
            changed = db.execute(
                "UPDATE scheduled_jobs SET enabled=? WHERE job_id=?",
                (1 if enabled else 0, job_id)).rowcount
        if changed != 1:
            raise ValueError(f"unknown job_id: {job_id}")
        job = self.get_job(job_id)
        assert job is not None
        return job

    def remove_job(self, job_id: str) -> bool:
        with closing(self._connect()) as db:
            return db.execute(
                "DELETE FROM scheduled_jobs WHERE job_id=?",
                (job_id,)).rowcount == 1

    def recent_runs(self, limit: int = 10) -> list[ScheduledRun]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be within [1, 100]")
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM scheduled_runs ORDER BY started_at DESC, "
                "run_id DESC LIMIT ?", (limit,)).fetchall()
        return [ScheduledRun(
            run_id=r["run_id"], job_id=r["job_id"],
            started_at=r["started_at"], finished_at=r["finished_at"],
            status=r["status"], summary=r["summary"],
            audit_id=r["audit_id"], verdict=r["verdict"]) for r in rows]

    def alerts(self, *, unacknowledged_only: bool = False,
               limit: int = 20) -> list[dict]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be within [1, 100]")
        query = "SELECT * FROM scheduler_alerts"
        if unacknowledged_only:
            query += " WHERE acknowledged=0"
        query += " ORDER BY at DESC LIMIT ?"
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(query, (limit,))]

    # ---------------------------------------------------------- tick
    def _next_after(self, job: ScheduledJob,
                    moment: datetime) -> datetime:
        # 跳过错过的周期，不补跑爆发：从当前时刻起算下一周期。
        if job.schedule_type == SCHEDULE_INTERVAL:
            return moment + timedelta(seconds=job.interval_seconds or 0)
        return next_daily_run(job.daily_time or "", after=moment)

    def tick(self, runner: Callable[[ScheduledJob], Any], *,
             now: datetime | None = None) -> list[TickOutcome]:
        """推进一格：执行全部到期任务并记录/告警，不常驻。"""
        moment = _aware(now)
        outcomes: list[TickOutcome] = []
        while True:
            claimed = self._claim_due(moment)
            if claimed is None:
                return outcomes
            job, run_id, next_run = claimed
            status, summary, audit_id, verdict = self._execute(
                runner, job)
            finished = _aware(now) if now is not None \
                else datetime.now().astimezone()
            alert = status != "completed"
            with closing(self._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE scheduled_runs SET finished_at=?, status=?, "
                    "summary=?, audit_id=?, verdict=? WHERE run_id=?",
                    (finished.isoformat(), status, summary[:2000],
                     audit_id, verdict, run_id))
                db.execute(
                    "UPDATE scheduled_jobs SET last_status=? "
                    "WHERE job_id=?", (status, job.job_id))
                if alert:
                    db.execute(
                        "INSERT INTO scheduler_alerts VALUES "
                        "(?,?,?,?,?,?,0)",
                        (str(uuid.uuid4()), finished.isoformat(),
                         job.job_id, run_id,
                         "error" if status == "failed" else "warning",
                         f"定时任务「{job.name}」{status}："
                         f"{summary[:500]}"))
                db.commit()
            outcomes.append(TickOutcome(
                job_id=job.job_id, name=job.name, status=status,
                summary=summary, audit_id=audit_id, verdict=verdict,
                next_run_at=next_run, alert_created=alert))

    def _claim_due(self, moment: datetime):
        """原子认领一个到期任务：先推进 next_run 并落 running 记录，
        并发 tick 不会重复执行同一周期。"""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT * FROM scheduled_jobs WHERE enabled=1 "
                "ORDER BY next_run_at, job_id").fetchall()
            due = None
            for row in rows:
                try:
                    next_run = datetime.fromisoformat(row["next_run_at"])
                except ValueError:
                    continue
                if next_run.tzinfo is None:
                    next_run = next_run.replace(tzinfo=timezone.utc)
                if next_run <= moment:
                    due = row
                    break
            if due is None:
                db.rollback()
                return None
            job = self._job(due)
            next_run = self._next_after(job, moment)
            run_id = str(uuid.uuid4())
            db.execute(
                "UPDATE scheduled_jobs SET last_run_at=?, next_run_at=? "
                "WHERE job_id=? AND next_run_at=?",
                (moment.isoformat(), next_run.isoformat(), job.job_id,
                 job.next_run_at))
            db.execute(
                "INSERT INTO scheduled_runs VALUES (?,?,?,NULL,'running',"
                "'',NULL,NULL)", (run_id, job.job_id, moment.isoformat()))
            db.commit()
            return job, run_id, next_run.isoformat()

    @staticmethod
    def _execute(runner, job: ScheduledJob):
        try:
            result = runner(job)
        except Exception as exc:  # runner 失败必须落记录+告警，不吞
            return ("failed",
                    f"执行异常 {type(exc).__name__}: {exc}"[:500],
                    None, None)
        def field(name, default=None):
            if isinstance(result, dict):
                return result.get(name, default)
            return getattr(result, name, default)
        status = str(field("status", "failed") or "failed")
        summary = str(field("summary", "") or "")
        return status, summary, field("audit_id"), field("verdict")
