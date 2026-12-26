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
# 单次 tick 执行上限：runner 期间新增到期任务/篡改 next_run_at
# 也不能让一格 tick 无限循环，剩余到期任务留到下一格。
MAX_TICK_EXECUTIONS = 100
MAX_ARGUMENTS_BYTES = 4000
_DAILY_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_JOB_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def _aware(now: datetime | None) -> datetime:
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return moment


def next_daily_run(daily_time: str, *, after: datetime) -> datetime:
    """下一次每日时刻（严格晚于 after，使用 after 的时区）。"""
    match = _DAILY_RE.fullmatch(daily_time) \
        if isinstance(daily_time, str) else None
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


def _validate_arguments(arguments: Any) -> dict[str, Any]:
    """arguments 须为有界 JSON 对象（定义与 tick 复验共用）。

    只读工具参数本是标量；允许有限嵌套但限深度/节点数/字符串
    长度与总编码大小，防篡改库塞入巨型或深层结构拖垮 tick。
    """
    if not isinstance(arguments, dict) or len(arguments) > 16 \
            or "__corrupt__" in arguments:
        raise ValueError("job arguments must be an object (<=16 keys)")
    nodes = 0

    def walk(value: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > 64 or depth > 3:
            raise ValueError("job arguments exceed nesting/size limit")
        if isinstance(value, dict):
            if len(value) > 16:
                raise ValueError("job arguments exceed size limit")
            for key, item in value.items():
                if not isinstance(key, str) or not 1 <= len(key) <= 64:
                    raise ValueError("job argument keys must be text")
                walk(item, depth + 1)
        elif isinstance(value, list):
            if len(value) > 16:
                raise ValueError("job arguments exceed size limit")
            for item in value:
                walk(item, depth + 1)
        elif isinstance(value, str):
            if len(value) > 1000:
                raise ValueError("job argument text exceeds limit")
        elif value is None or type(value) in (bool, int):
            pass
        elif type(value) is float:
            if value != value or value in (float("inf"),
                                           float("-inf")):
                raise ValueError("job argument number must be finite")
        else:
            raise ValueError("job argument value type not allowed")

    walk(arguments, 0)
    try:
        encoded = json.dumps(arguments, ensure_ascii=False)
    except (TypeError, ValueError, RecursionError):
        raise ValueError("job arguments must be JSON-serializable") \
            from None
    if len(encoded) > MAX_ARGUMENTS_BYTES:
        raise ValueError("job arguments exceed size limit")
    return arguments


def _validate_job_definition(job: ScheduledJob) -> None:
    """全字段复验一条 job 定义；不合法抛 ValueError（fail-closed）。

    add_job 定义时与 tick 执行前共用同一口径：库中定义被篡改
    （换写/交易工具、interval 压到下限以下、schedule_type 与
    字段不一致、arguments 类型/大小越界等）一律不执行。
    """
    if not isinstance(job.job_id, str) \
            or not _JOB_ID_RE.fullmatch(job.job_id):
        raise ValueError("job_id must be lowercase slug")
    if not isinstance(job.name, str) or not job.name.strip() \
            or len(job.name) > 120:
        raise ValueError("job name must be 1..120 chars")
    if not isinstance(job.goal, str) or not job.goal.strip() \
            or len(job.goal) > 1000:
        raise ValueError("job goal must be 1..1000 chars")
    if not isinstance(job.tool_id, str) \
            or job.tool_id not in READONLY_TOOL_IDS:
        raise ValueError(
            "scheduled jobs are read-only inspection only; "
            f"tool {job.tool_id!r} is not allowlisted")
    _validate_arguments(job.arguments)
    if job.schedule_type == SCHEDULE_INTERVAL:
        if type(job.interval_seconds) is not int or not (
                MIN_INTERVAL_SECONDS <= job.interval_seconds
                <= MAX_INTERVAL_SECONDS):
            raise ValueError(
                f"interval_seconds must be within "
                f"[{MIN_INTERVAL_SECONDS}, {MAX_INTERVAL_SECONDS}]")
        if job.daily_time is not None:
            raise ValueError(
                "interval job must not carry daily_time")
    elif job.schedule_type == SCHEDULE_DAILY:
        if not isinstance(job.daily_time, str) \
                or not _DAILY_RE.fullmatch(job.daily_time):
            raise ValueError("daily_time must be HH:MM (24h)")
        if job.interval_seconds is not None:
            raise ValueError(
                "daily job must not carry interval_seconds")
    else:
        raise ValueError(
            f"unknown schedule_type {job.schedule_type!r}")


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
        if (interval_seconds is None) == (daily_time is None):
            raise ValueError(
                "exactly one of interval_seconds/daily_time is required")
        schedule_type = SCHEDULE_INTERVAL \
            if interval_seconds is not None else SCHEDULE_DAILY
        job_id = job_id or f"job-{uuid.uuid4().hex[:12]}"
        # 定义时与 tick 复验同一全字段口径（含 arguments 类型/大小）。
        _validate_job_definition(ScheduledJob(
            job_id=job_id, name=name, schedule_type=schedule_type,
            interval_seconds=interval_seconds, daily_time=daily_time,
            goal=goal, tool_id=tool_id,
            arguments={} if arguments is None else arguments,
            enabled=bool(enabled), created_at=moment.isoformat(),
            last_run_at=None, next_run_at=moment.isoformat(),
            last_status=None))
        arguments = dict(arguments or {})
        encoded = json.dumps(arguments, ensure_ascii=False)
        if schedule_type == SCHEDULE_INTERVAL:
            next_run = moment + timedelta(seconds=interval_seconds)
        else:
            next_run = next_daily_run(daily_time or "", after=moment)
        if run_immediately:
            next_run = moment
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
        try:
            arguments = json.loads(row["arguments_json"])
        except (TypeError, ValueError, RecursionError):
            # 损坏标记：list/get 不崩溃，tick 复验必然拒绝执行。
            arguments = {"__corrupt__": True}
        return ScheduledJob(
            job_id=row["job_id"], name=row["name"],
            schedule_type=row["schedule_type"],
            interval_seconds=row["interval_seconds"],
            daily_time=row["daily_time"], goal=row["goal"],
            tool_id=row["tool_id"],
            arguments=arguments,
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
        """推进一格：执行全部到期任务并记录/告警，不常驻。

        每格 tick 落一条心跳（scheduler_heartbeats），供仪表盘/
        控制台/健康检查/规则判断调度是否还活着；无到期任务也
        落心跳（计划任务挂载后靠它证明在跑）。
        """
        moment = _aware(now)
        try:
            outcomes = self._tick_due(runner, moment, now)
        except Exception as exc:
            from .scheduler_setup import safe_record_tick_heartbeat
            safe_record_tick_heartbeat(
                self.db_path, source="scheduler", status="failed",
                detail=f"{type(exc).__name__}: {exc}"[:500],
                now=moment)
            raise
        from .scheduler_setup import safe_record_tick_heartbeat
        failed = sum(1 for o in outcomes if o.status != "completed")
        safe_record_tick_heartbeat(
            self.db_path, source="scheduler",
            status="failed" if failed else "ok",
            detail=f"到期任务 {len(outcomes)} 个，失败 {failed} 个",
            now=moment)
        return outcomes

    def _tick_due(self, runner: Callable[[ScheduledJob], Any],
                  moment: datetime,
                  now: datetime | None) -> list[TickOutcome]:
        outcomes: list[TickOutcome] = []
        while len(outcomes) < MAX_TICK_EXECUTIONS:
            claimed = self._claim_due(moment)
            if claimed is None:
                return outcomes
            job, run_id, next_run, invalid = claimed
            if invalid is not None:
                # 篡改/损坏定义：已记失败+告警并禁用，绝不执行。
                outcomes.append(invalid)
                continue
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
        return outcomes

    def _claim_due(self, moment: datetime):
        """原子认领一个到期任务：先推进 next_run 并落 running 记录，
        并发 tick 不会重复执行同一周期。

        认领前对库中定义全字段复验（防篡改）：不合法定义不执行，
        落 failed 运行记录 + 告警并禁用该 job（防每格重复告警），
        返回 invalid outcome 由 tick 汇总后继续处理其余任务。
        next_run_at 损坏同样按篡改处理，不再静默跳过。
        """
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT * FROM scheduled_jobs WHERE enabled=1 "
                "ORDER BY next_run_at, job_id").fetchall()
            due = None
            invalid: tuple[Any, str] | None = None
            for row in rows:
                try:
                    next_run = datetime.fromisoformat(row["next_run_at"])
                except (TypeError, ValueError):
                    invalid = (row, "next_run_at is not a timestamp")
                    break
                if next_run.tzinfo is None:
                    next_run = next_run.replace(tzinfo=timezone.utc)
                if next_run <= moment:
                    due = row
                    break
            if due is None and invalid is None:
                db.rollback()
                return None
            if invalid is None:
                try:
                    job = self._job(due)
                    _validate_job_definition(job)
                except ValueError as exc:
                    invalid = (due, str(exc))
            if invalid is not None:
                row, reason = invalid
                job_id = row["job_id"] if isinstance(
                    row["job_id"], str) else str(row["job_id"])[:64]
                name = row["name"] if isinstance(
                    row["name"], str) and row["name"] else job_id
                summary = f"任务定义复验失败，已禁用未执行：{reason}"[:500]
                run_id = str(uuid.uuid4())
                db.execute(
                    "INSERT INTO scheduled_runs VALUES "
                    "(?,?,?,?, 'failed', ?, NULL, NULL)",
                    (run_id, job_id, moment.isoformat(),
                     moment.isoformat(), summary))
                db.execute(
                    "UPDATE scheduled_jobs SET enabled=0, "
                    "last_status='failed', last_run_at=? "
                    "WHERE job_id=?",
                    (moment.isoformat(), row["job_id"]))
                db.execute(
                    "INSERT INTO scheduler_alerts VALUES "
                    "(?,?,?,?,?,?,0)",
                    (str(uuid.uuid4()), moment.isoformat(), job_id,
                     run_id, "error",
                     f"定时任务「{name[:120]}」定义复验失败，"
                     f"已禁用：{reason[:400]}"))
                db.commit()
                outcome = TickOutcome(
                    job_id=job_id, name=name[:120], status="failed",
                    summary=summary, audit_id=None, verdict=None,
                    next_run_at=str(row["next_run_at"])[:64],
                    alert_created=True)
                return None, run_id, outcome.next_run_at, outcome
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
            return job, run_id, next_run.isoformat(), None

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
        status = str(field("status", "failed") or "failed")[:64]
        summary = str(field("summary", "") or "")
        audit_id = field("audit_id")
        verdict = field("verdict")
        return (status, summary,
                None if audit_id is None else str(audit_id)[:200],
                None if verdict is None else str(verdict)[:200])
