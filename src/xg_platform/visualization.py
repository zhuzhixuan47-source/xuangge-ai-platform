"""数据可视化聚合：任务/工具/活动/记忆的只读统计（零成本、离线）。

供仪表盘（tools/dashboard.py）与本地控制台（local_console）共用：
按日完成量、成功率、工具调用分布、近 7 天 × 24 小时活动热力、
记忆增长曲线、首页迷你趋势。全部只读查询本地 SQLite，逐源降级：
某个库缺失/损坏只让对应图表为空，并在 ``source_health`` 里如实
标注 status（ok|missing|corrupt|partial）与错误类型，绝不编造
数据、绝不把部分失败拼凑成完整口径、绝不拖垮整页。

预算口径与执法层 agent_goals 对齐：步数按 goal_steps.units 求和
（非法 units 按 MAX_STEP_UNITS=100 全额计），成本 Decimal 严格
解析（非法/负数/Inf/NaN 按终身上限全额计，fail-closed），
cap=0 且有用量时利用率 >=1。用量查询失败时预算整段降级为
None 并标注，绝不填 0 冒充无用量。

所有计数在 Python 侧钳制为非负 int，标签剥离双向控制符/换行/
NUL 并脱敏密钥模式后返回，渲染层仍须转义（防存储型 XSS）。
"""
from __future__ import annotations

import math
import os
import re
import sqlite3
import statistics
import time
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

MAX_DAYS = 90
DEFAULT_DAYS = 14
HEATMAP_DAYS = 7
TOP_TOOLS = 8
TOP_AGENTS = 12
TOP_GOALS = 10
MAX_ANOMALIES = 20
MAX_ANOMALY_INPUT = 1000

# 与 agent_goals 执法口径对齐的常量（此处不 import 执法层，
# 避免可视化聚合拖入 autonomy/observability 依赖链）。
MAX_STEP_UNITS = 100
MAX_STEPS_HARD_CAP = 50
MAX_COST_HARD_CAP = Decimal("5")
STEP_COST_FLOOR = Decimal("0.0005")
LIFETIME_MAX_STEPS_HARD_CAP = 500
LIFETIME_MAX_COST_HARD_CAP = Decimal("50")
LIFETIME_BUDGET_MULTIPLIER = 10

MAX_GOALS_FETCH = 1000       # 与执法 MAX_TOTAL_GOALS 对齐
MAX_USAGE_ROWS = 20000       # goal_steps 用量行流式聚合上限
MAX_GOAL_ID_CHARS = 200
_COUNT_CAP = 10 ** 9
_SQLITE_TIMEOUT = 1.0        # 连接/锁等待上限（秒）
_QUERY_DEADLINE = 2.0        # 单查询时限（秒，progress handler）
_TOTAL_DEADLINE = 8.0        # collect 全程时限（秒）

_CONTROL_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f"
    r"\u202a-\u202e\u2066-\u2069\ufeff]")
_SECRET_RES = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{4,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{8,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}"),
    re.compile(r"(?i)\bBearer\s+\S+"),
    re.compile(
        r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|"
        r"secret|password|passwd)\s*[:=]\s*\S+"),
)


def _count(value) -> int:
    """Coerce an untrusted stored count to a non-negative int.

    OverflowError（inf/超大 float）与非有限值一律钳制，绝不抛错：
    +inf 按上限计（fail-closed 不低估），NaN/-inf 按 0。
    """
    if isinstance(value, bool):
        return 0
    if isinstance(value, float):
        if math.isnan(value) or value <= 0:
            return 0
        if math.isinf(value) or value >= _COUNT_CAP:
            return _COUNT_CAP
        return int(value)
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, min(number, _COUNT_CAP))


def _finite(value, cap: float = 1e9) -> float:
    """Coerce untrusted stored number to a finite clamped float."""
    if isinstance(value, bool):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if math.isnan(number):
        return 0.0
    if math.isinf(number):
        return cap if number > 0 else 0.0
    return max(0.0, min(number, cap))


def _clean_label(value, limit: int = 80) -> str:
    """标签清洗：剥离双向控制符/换行/NUL/控制符，脱敏密钥模式。"""
    if value is None:
        text = ""
    elif isinstance(value, bytes):
        text = value.decode("utf-8", "replace")
    else:
        text = str(value)
    text = _CONTROL_RE.sub(" ", text)
    for pattern in _SECRET_RES:
        if pattern.groups:
            text = pattern.sub(r"\1=[已脱敏]", text)
        else:
            text = pattern.sub("[已脱敏]", text)
    text = " ".join(text.split())
    return text[:limit]


def _parse_decimal(value) -> Decimal | None:
    """与 agent_goals._parse_decimal 同口径：有限 Decimal 或 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, OverflowError):
        return None
    return number if number.is_finite() else None


def _clamp_int(value, *, minimum: int, maximum: int,
               fallback: int) -> int:
    """与 agent_goals._clamp_int 同口径的 DB 行整数净化。"""
    if isinstance(value, bool):
        return fallback
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return fallback
    if isinstance(value, float) and not value.is_integer():
        return fallback
    if isinstance(value, str) and value.strip() != str(number):
        return fallback
    return max(minimum, min(maximum, number))


def _clamp_cost(value, *, maximum: Decimal,
                fallback: Decimal) -> Decimal:
    """与 agent_goals._clamp_cost 同口径：非法/非正 fail-closed。"""
    number = _parse_decimal(value)
    if number is None or number <= 0:
        return fallback
    return min(maximum, number)


class _SourceError(Exception):
    """单源失败：status 为 missing|corrupt|partial，error 为类型名。"""

    def __init__(self, status: str, error: str,
                 note: str | None = None):
        super().__init__(f"{status}:{error}")
        self.status = status
        self.error = error
        self.note = note


def _health_entry(status: str, error: str | None = None,
                  note: str | None = None, source: str | None = None,
                  symlink: bool = False) -> dict:
    return {"status": status, "error": error, "note": note,
            "source": source, "symlink": bool(symlink)}


class _DbPool:
    """同库单连接池：只读 URI、timeout=1、query_only、总时限。

    同一 collect 内同一 DB 文件只开一条连接（失败也缓存，不反复
    重试损坏库）；progress handler 强制单查询与全程总时限，
    超时中断查询并按 corrupt/QueryTimeout 降级标注。
    """

    def __init__(self):
        self._conns: dict[str, sqlite3.Connection] = {}
        self._failures: dict[str, _SourceError] = {}
        self._symlinks: dict[str, bool] = {}
        self._deadline = time.monotonic() + _TOTAL_DEADLINE
        self._query_deadline = self._deadline

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for conn in self._conns.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass
        self._conns.clear()
        return False

    def is_symlink(self, db_path: Path) -> bool:
        key = str(db_path)
        if key not in self._symlinks:
            try:
                self._symlinks[key] = Path(db_path).is_symlink()
            except OSError:
                self._symlinks[key] = False
        return self._symlinks[key]

    def _connection(self, db_path: Path) -> sqlite3.Connection:
        key = str(db_path)
        if key in self._conns:
            return self._conns[key]
        if key in self._failures:
            raise self._failures[key]
        path = Path(db_path)
        self.is_symlink(path)  # 记录 symlink 来源标注
        try:
            exists = os.path.lexists(path)
            is_file = path.is_file()
        except OSError as exc:
            failure = _SourceError("corrupt", type(exc).__name__)
            self._failures[key] = failure
            raise failure
        if not exists:
            failure = _SourceError("missing", "FileNotFound")
            self._failures[key] = failure
            raise failure
        if not is_file:
            failure = _SourceError("corrupt", "NotRegularFile")
            self._failures[key] = failure
            raise failure
        try:
            # Path.as_uri 做 percent 编码：路径含 ? # 空格等
            # 不会被误解析为 URI 参数而打开错误文件。
            uri = Path(os.path.abspath(path)).as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True,
                                   timeout=_SQLITE_TIMEOUT)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            conn.set_progress_handler(self._progress, 1000)
        except (sqlite3.Error, OSError, ValueError) as exc:
            failure = _SourceError("corrupt", type(exc).__name__)
            self._failures[key] = failure
            raise failure
        self._conns[key] = conn
        return conn

    def _progress(self) -> int:
        return 1 if time.monotonic() > self._query_deadline else 0

    def _arm_deadline(self) -> None:
        self._query_deadline = min(
            self._deadline, time.monotonic() + _QUERY_DEADLINE)
        if time.monotonic() > self._deadline:
            raise _SourceError("corrupt", "QueryTimeout",
                               "collect_total_deadline")

    def _wrap_error(self, exc: Exception) -> _SourceError:
        if time.monotonic() > self._query_deadline:
            return _SourceError("corrupt", "QueryTimeout")
        return _SourceError("corrupt", type(exc).__name__)

    def query(self, db_path: Path, query: str,
              params: tuple = ()) -> list[dict]:
        """只读查询；失败抛 _SourceError（不返回 None 混淆口径）。"""
        conn = self._connection(db_path)
        self._arm_deadline()
        try:
            with closing(conn.execute(query, params)) as cursor:
                return [dict(row) for row in cursor]
        except (sqlite3.Error, OverflowError, ValueError) as exc:
            raise self._wrap_error(exc)

    def iterate(self, db_path: Path, query: str, params: tuple = ()):
        """流式只读查询（用量行聚合用，避免整表载入内存）。"""
        conn = self._connection(db_path)
        self._arm_deadline()
        try:
            with closing(conn.execute(query, params)) as cursor:
                for row in cursor:
                    yield dict(row)
        except (sqlite3.Error, OverflowError, ValueError) as exc:
            raise self._wrap_error(exc)

    def columns(self, db_path: Path, table: str) -> set[str]:
        # table 仅为内部固定字面量，绝不接受外部输入拼接。
        if table not in ("agent_goals", "goal_steps", "agent_tasks",
                         "tool_audit", "agent_memories"):
            raise _SourceError("corrupt", "UnknownTable")
        rows = self.query(db_path, f"PRAGMA table_info({table})")
        if not rows:
            raise _SourceError("corrupt", "MissingTable", table)
        return {str(row.get("name") or "") for row in rows}


def _date_window(days: int, now: datetime) -> list[str]:
    today = now.date()
    return [(today - timedelta(days=offset)).isoformat()
            for offset in range(days - 1, -1, -1)]


_STATUS_BUCKET = (
    "CASE WHEN status = 'completed' THEN 'completed' "
    "WHEN status = 'failed' THEN 'failed' ELSE 'other' END")


def _daily_tasks(pool: _DbPool, state_db: Path, dates: list[str],
                 health: dict):
    # SQL 内收敛三桶：任意多 distinct status 也只返回 days*3 行。
    try:
        rows = pool.query(
            state_db,
            f"SELECT substr(created_at, 1, 10) AS day, "
            f"{_STATUS_BUCKET} AS bucket, COUNT(*) AS n "
            "FROM agent_tasks "
            "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
            "GROUP BY day, bucket LIMIT ?",
            (dates[0], dates[-1], len(dates) * 3))
    except _SourceError as exc:
        health["daily_tasks"] = _health_entry(
            exc.status, exc.error, exc.note,
            state_db.name, pool.is_symlink(state_db))
        return None
    by_day = {day: {"date": day, "completed": 0, "failed": 0,
                    "other": 0, "total": 0} for day in dates}
    for row in rows:
        entry = by_day.get(str(row.get("day") or ""))
        if entry is None:
            continue
        n = _count(row.get("n"))
        bucket = row.get("bucket")
        entry[bucket if bucket in ("completed", "failed")
              else "other"] += n
        entry["total"] += n
    health["daily_tasks"] = _health_entry(
        "ok", source=state_db.name,
        symlink=pool.is_symlink(state_db))
    return [by_day[day] for day in dates]


def _success(pool: _DbPool, state_db: Path, health: dict):
    try:
        rows = pool.query(
            state_db,
            f"SELECT {_STATUS_BUCKET} AS bucket, COUNT(*) AS n "
            "FROM agent_tasks GROUP BY bucket LIMIT 3")
    except _SourceError as exc:
        health["success"] = _health_entry(
            exc.status, exc.error, exc.note,
            state_db.name, pool.is_symlink(state_db))
        return None
    counts = {"completed": 0, "failed": 0, "other": 0}
    for row in rows:
        bucket = row.get("bucket")
        if bucket in counts:
            counts[bucket] += _count(row.get("n"))
    total = sum(counts.values())
    health["success"] = _health_entry(
        "ok", source=state_db.name,
        symlink=pool.is_symlink(state_db))
    return {"total": total, "completed": counts["completed"],
            "failed": counts["failed"], "other": counts["other"],
            "rate": (counts["completed"] / total) if total else None}


def _shape_tools(rows: list[dict], source: str, total: int,
                 fallback_note: str | None = None) -> dict:
    entries = [{"tool_id": _clean_label(row.get("tool_id"), 80)
                or "未知工具",
                "count": _count(row.get("n"))} for row in rows]
    entries = [e for e in entries if e["count"] > 0]
    # total 为单独 COUNT 的真实总量，不受 GROUP BY LIMIT 截断；
    # 「其他」= 真实总量 - Top8，含 LIMIT 之外的长尾。
    total = max(_count(total), sum(e["count"] for e in entries))
    top = entries[:TOP_TOOLS]
    rest = total - sum(e["count"] for e in top)
    if rest > 0:
        top.append({"tool_id": "其他", "count": rest})
    for entry in top:
        entry["share"] = (entry["count"] / total) if total else 0.0
    shaped = {"source": source, "total": total, "tools": top,
              "truncated": len(entries) > TOP_TOOLS,
              "groups_truncated": len(rows) > 64}
    if fallback_note:
        shaped["fallback"] = True
        shaped["note"] = fallback_note
    return shaped


def _tool_rows(pool: _DbPool, db_path: Path, table: str,
               where: str = ""):
    rows = pool.query(
        db_path,
        f"SELECT substr(tool_id, 1, 80) AS tool_id, COUNT(*) AS n "
        f"FROM {table} {where} "
        "GROUP BY substr(tool_id, 1, 80) "
        "ORDER BY n DESC, tool_id LIMIT 65")
    total_rows = pool.query(
        db_path, f"SELECT COUNT(*) AS n FROM {table} {where}")
    total = _count(total_rows[0].get("n")) if total_rows else 0
    return rows, total


def _tool_distribution(pool: _DbPool, data_dir: Path, state_db: Path,
                       health: dict):
    """工具分布：审计库优先；审计库不可用回退任务记录并标注。"""
    audit_errors: list[_SourceError] = []
    for name in ("tool_audit.sqlite3", "audit.sqlite3"):
        audit_db = data_dir / name
        try:
            rows, total = _tool_rows(pool, audit_db, "tool_audit")
        except _SourceError as exc:
            audit_errors.append(exc)
            continue
        if audit_errors:
            health["tool_distribution"] = _health_entry(
                "partial", audit_errors[0].error,
                "audit_db_unavailable_fallback",
                name, pool.is_symlink(audit_db))
            return _shape_tools(
                rows, "tool_audit", total,
                "审计库不可用，已回退到备用审计库口径")
        health["tool_distribution"] = _health_entry(
            "ok", source=name, symlink=pool.is_symlink(audit_db))
        return _shape_tools(rows, "tool_audit", total)
    try:
        rows, total = _tool_rows(
            pool, state_db, "agent_tasks",
            "WHERE tool_id IS NOT NULL AND tool_id != ''")
    except _SourceError as exc:
        status = ("corrupt" if "corrupt" in
                  [e.status for e in audit_errors] + [exc.status]
                  else "missing")
        health["tool_distribution"] = _health_entry(
            status, exc.error, "audit_and_tasks_unavailable",
            state_db.name, pool.is_symlink(state_db))
        return None
    first = audit_errors[0] if audit_errors else None
    health["tool_distribution"] = _health_entry(
        "partial", first.error if first else None,
        "audit_db_unavailable_fallback_agent_tasks",
        state_db.name, pool.is_symlink(state_db))
    return _shape_tools(
        rows, "agent_tasks", total,
        "审计库不可用，已回退到任务记录口径")


_HOUR_BUCKET = (
    "CASE WHEN substr(created_at, 12, 2) GLOB '[0-2][0-9]' "
    "AND CAST(substr(created_at, 12, 2) AS INTEGER) <= 23 "
    "THEN CAST(substr(created_at, 12, 2) AS INTEGER) ELSE -1 END")
_AUDIT_HOUR_BUCKET = _HOUR_BUCKET.replace("created_at", "at")


def _activity(pool: _DbPool, state_db: Path, data_dir: Path,
              dates: list[str], health: dict):
    """近 HEATMAP_DAYS 天 × 24 小时活动（任务 + 工具调用）。

    任一源失败只标注 partial 与缺失部分，绝不把单源数据冒充
    双源总量；双源皆失败整段降级 None。
    """
    heat_dates = dates[-HEATMAP_DAYS:]
    grid = {day: [0] * 24 for day in heat_dates}
    missing_parts: list[str] = []
    errors: list[_SourceError] = []
    found = False
    try:
        task_rows = pool.query(
            state_db,
            "SELECT substr(created_at, 1, 10) AS day, "
            f"{_HOUR_BUCKET} AS hour, COUNT(*) AS n "
            "FROM agent_tasks "
            "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
            "GROUP BY day, hour LIMIT ?",
            (heat_dates[0], heat_dates[-1], len(heat_dates) * 25))
    except _SourceError as exc:
        task_rows = None
        missing_parts.append("agent_tasks")
        errors.append(exc)
    if task_rows is not None:
        found = True
        _fill_grid(grid, task_rows)
    audit_found = False
    audit_failed = False
    for name in ("tool_audit.sqlite3", "audit.sqlite3"):
        try:
            tool_rows = pool.query(
                data_dir / name,
                "SELECT substr(at, 1, 10) AS day, "
                f"{_AUDIT_HOUR_BUCKET} AS hour, COUNT(*) AS n "
                "FROM tool_audit "
                "WHERE substr(at, 1, 10) BETWEEN ? AND ? "
                "GROUP BY day, hour LIMIT ?",
                (heat_dates[0], heat_dates[-1],
                 len(heat_dates) * 25))
        except _SourceError as exc:
            errors.append(exc)
            audit_failed = True
            continue
        audit_found = True
        found = True
        _fill_grid(grid, tool_rows)
        break
    if not audit_found:
        missing_parts.append("tool_audit")
    if not found:
        status = ("corrupt" if any(e.status == "corrupt"
                                   for e in errors) else "missing")
        health["activity"] = _health_entry(
            status, errors[0].error if errors else None,
            "activity_sources_unavailable", state_db.name,
            pool.is_symlink(state_db))
        return None
    hourly = [sum(grid[day][hour] for day in heat_dates)
              for hour in range(24)]
    if missing_parts or audit_failed:
        health["activity"] = _health_entry(
            "partial", errors[0].error if errors else None,
            "activity_partial:" + ",".join(
                missing_parts or ["tool_audit_fallback"]),
            state_db.name, pool.is_symlink(state_db))
    else:
        health["activity"] = _health_entry(
            "ok", source=state_db.name,
            symlink=pool.is_symlink(state_db))
    return {
        "dates": heat_dates,
        "grid": [grid[day] for day in heat_dates],
        "hourly": [{"hour": hour, "count": hourly[hour]}
                   for hour in range(24)],
        "max": max(hourly + [max(row) for row in grid.values()] + [0]),
        "total": sum(hourly),
        "partial": bool(missing_parts or audit_failed),
        "missing_parts": missing_parts,
    }


def _fill_grid(grid: dict, rows: list[dict]) -> None:
    for row in rows:
        day = str(row.get("day") or "")
        if day not in grid:
            continue
        hour = row.get("hour")
        if isinstance(hour, bool) or not isinstance(hour, int):
            continue
        if 0 <= hour <= 23:
            grid[day][hour] += _count(row.get("n"))


def _memory_growth(pool: _DbPool, memory_db: Path, dates: list[str],
                   health: dict):
    # 基线与按日同表双查询：任一失败整段降级，不拼凑曲线。
    try:
        baseline_rows = pool.query(
            memory_db,
            "SELECT COUNT(*) AS n FROM agent_memories "
            "WHERE substr(created_at, 1, 10) < ?",
            (dates[0],))
        daily_rows = pool.query(
            memory_db,
            "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS n "
            "FROM agent_memories "
            "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
            "GROUP BY day LIMIT ?",
            (dates[0], dates[-1], len(dates)))
    except _SourceError as exc:
        health["memory_growth"] = _health_entry(
            exc.status, exc.error, exc.note,
            memory_db.name, pool.is_symlink(memory_db))
        return None
    added = {str(row.get("day") or ""): _count(row.get("n"))
             for row in daily_rows}
    cumulative = _count(baseline_rows[0]["n"]) if baseline_rows else 0
    points = []
    for day in dates:
        cumulative += added.get(day, 0)
        points.append({"date": day, "added": added.get(day, 0),
                       "cumulative": cumulative})
    health["memory_growth"] = _health_entry(
        "ok", source=memory_db.name,
        symlink=pool.is_symlink(memory_db))
    return {"baseline": points[0]["cumulative"] - points[0]["added"],
            "total": cumulative, "points": points}


def _collaboration(pool: _DbPool, state_db: Path, dates: list[str],
                   health: dict):
    """协作图数据：派单流向与各智能体任务量/裁决。

    agent 先在 SQL 内按智能体聚合（状态/裁决收敛为计数列），
    排序后 LIMIT，截断口径真实；flows/tools 总量单独 COUNT。
    任一子查询失败整段降级 None（partial 标注），不拼凑。
    """
    window = (dates[0], dates[-1])
    stage = 0
    try:
        flow_rows = pool.query(
            state_db,
            "SELECT substr(routed_agent, 1, 40) AS routed_agent, "
            "substr(executor_agent, 1, 40) AS executor_agent, "
            "COUNT(*) AS n FROM agent_tasks "
            "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
            "GROUP BY substr(routed_agent, 1, 40), "
            "substr(executor_agent, 1, 40) "
            "ORDER BY n DESC, routed_agent, executor_agent LIMIT 25",
            window)
        stage = 1
        total_rows = pool.query(
            state_db,
            "SELECT COUNT(*) AS n FROM agent_tasks "
            "WHERE substr(created_at, 1, 10) BETWEEN ? AND ?",
            window)
        stage = 2
        agent_rows = pool.query(
            state_db,
            "SELECT substr(executor_agent, 1, 40) AS agent, "
            "COUNT(*) AS total, "
            "SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) "
            "AS completed, "
            "SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) "
            "AS failed, "
            "SUM(CASE WHEN upper(substr(verdict, 1, 20)) = 'PASS' "
            "THEN 1 ELSE 0 END) AS audit_pass, "
            "SUM(CASE WHEN upper(substr(verdict, 1, 20)) = 'FAIL' "
            "THEN 1 ELSE 0 END) AS audit_fail "
            "FROM agent_tasks "
            "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
            "AND executor_agent IS NOT NULL AND executor_agent != '' "
            "GROUP BY substr(executor_agent, 1, 40) "
            "ORDER BY total DESC, agent LIMIT ?",
            (*window, TOP_AGENTS + 1))
        stage = 3
        agent_count_rows = pool.query(
            state_db,
            "SELECT COUNT(DISTINCT substr(executor_agent, 1, 40)) "
            "AS n FROM agent_tasks "
            "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
            "AND executor_agent IS NOT NULL AND executor_agent != ''",
            window)
    except _SourceError as exc:
        health["collaboration"] = _health_entry(
            "partial" if stage else exc.status, exc.error,
            exc.note or ("collaboration_partial_failure"
                         if stage else None),
            state_db.name, pool.is_symlink(state_db))
        return None
    flows = []
    for row in flow_rows[:24]:
        n = _count(row.get("n"))
        if not n:
            continue
        flows.append({
            "from": _clean_label(row.get("routed_agent"), 40)
            or "未派单",
            "to": _clean_label(row.get("executor_agent"), 40)
            or "未执行",
            "count": n})
    agents = []
    for row in agent_rows[:TOP_AGENTS]:
        name = _clean_label(row.get("agent"), 40)
        if not name:
            continue
        total = _count(row.get("total"))
        completed = min(total, _count(row.get("completed")))
        agents.append({
            "agent": name, "total": total,
            "completed": completed,
            "failed": min(total, _count(row.get("failed"))),
            "audit_pass": min(total, _count(row.get("audit_pass"))),
            "audit_fail": min(total, _count(row.get("audit_fail"))),
            "success_rate": (completed / total) if total else None})
    agent_count = (_count(agent_count_rows[0].get("n"))
                   if agent_count_rows else len(agents))
    health["collaboration"] = _health_entry(
        "ok", source=state_db.name,
        symlink=pool.is_symlink(state_db))
    return {
        "flows": flows,
        "flows_truncated": len(flow_rows) > 24,
        "agents": agents,
        "agent_count": agent_count,
        "agents_truncated": agent_count > len(agents),
        "total": _count(total_rows[0].get("n")) if total_rows else 0,
    }


def _performance(daily: list[dict] | None, collaboration,
                 health: dict):
    """绩效图数据：按日成功率走势 + 各智能体成功率（真实聚合）。"""
    if daily is None and not collaboration:
        health["performance"] = _health_entry(
            "missing", None, "derived_sources_unavailable")
        return None
    points = []
    for entry in daily or []:
        if not isinstance(entry, dict):
            continue
        total = _count(entry.get("total"))
        completed = min(total, _count(entry.get("completed")))
        points.append({
            "date": entry.get("date"),
            "total": total,
            "completed": completed,
            "failed": min(total, _count(entry.get("failed"))),
            "success_rate": (completed / total) if total else None})
    agent_rates = [
        {"agent": a["agent"], "total": a["total"],
         "success_rate": a["success_rate"]}
        for a in (collaboration or {}).get("agents", [])
        if isinstance(a, dict)]
    rated = [p["success_rate"] for p in points
             if p["success_rate"] is not None]
    partial = daily is None or not collaboration
    health["performance"] = _health_entry(
        "partial" if partial else "ok",
        note="performance_partial" if partial else None)
    return {"daily": points, "agents": agent_rates,
            "partial": partial,
            "avg_daily_rate": (sum(rated) / len(rated)) if rated else None}


def _goal_caps(row: dict) -> tuple[int, Decimal]:
    """终身上限净化（对齐执法，唯显式 0 保留以便利用率 >=1）。

    NULL 终身列按单次预算派生（×10 封顶）；非法/负数 fail-closed
    到最小额度；超大 clamp 硬顶；显式 0 原样保留——有用量时
    利用率按 >=1 计，绝不显示为无上限。
    """
    max_steps = _clamp_int(row.get("max_steps"), minimum=1,
                           maximum=MAX_STEPS_HARD_CAP, fallback=1)
    max_cost = _clamp_cost(row.get("max_cost_usd"),
                           maximum=MAX_COST_HARD_CAP,
                           fallback=STEP_COST_FLOOR)
    derived_steps = min(LIFETIME_MAX_STEPS_HARD_CAP,
                        max_steps * LIFETIME_BUDGET_MULTIPLIER)
    derived_cost = min(LIFETIME_MAX_COST_HARD_CAP,
                       max_cost * LIFETIME_BUDGET_MULTIPLIER)
    raw_steps = row.get("lifetime_max_steps")
    if raw_steps is None:
        cap_steps = derived_steps
    elif _parse_decimal(raw_steps) == 0 and not isinstance(
            raw_steps, bool):
        cap_steps = 0
    else:
        cap_steps = _clamp_int(
            raw_steps, minimum=1,
            maximum=LIFETIME_MAX_STEPS_HARD_CAP, fallback=1)
    raw_cost = row.get("lifetime_max_cost_usd")
    if raw_cost is None:
        cap_cost = derived_cost
    elif _parse_decimal(raw_cost) == 0:
        cap_cost = Decimal("0")
    else:
        cap_cost = _clamp_cost(
            raw_cost, maximum=LIFETIME_MAX_COST_HARD_CAP,
            fallback=STEP_COST_FLOOR)
    return cap_steps, cap_cost


def _ratio(used, cap) -> float | None:
    """利用率：cap=0 且有用量 -> 1.0（已耗尽），无用量 -> None。"""
    if cap and cap > 0:
        return float(used) / float(cap)
    return 1.0 if used and used > 0 else None


def _budget(pool: _DbPool, state_db: Path, health: dict):
    """预算图数据：目标终身预算用量与利用率（执法口径）。

    用量按 goal_id IN 精确查（分块），units 非法按 100 全额，
    成本非法/负/Inf 按上限全额；用量查询失败整段降级 None
    并标注 partial，绝不填 0。goal_count 单独 COUNT 真实计数，
    抓取截断如实标注。
    """
    stage = 0
    try:
        goal_columns = pool.columns(state_db, "agent_goals")
        required = {"goal_id", "title", "status", "max_steps"}
        if not required.issubset(goal_columns):
            raise _SourceError("corrupt", "MissingColumn",
                               "agent_goals")
        count_rows = pool.query(
            state_db, "SELECT COUNT(*) AS n FROM agent_goals")
        goal_count = _count(count_rows[0].get("n")) if count_rows else 0
        stage = 1
        max_cost_expr = ("max_cost_usd" if "max_cost_usd" in goal_columns
                         else "NULL AS max_cost_usd")
        lifetime_steps_expr = (
            "lifetime_max_steps" if "lifetime_max_steps" in goal_columns
            else "NULL AS lifetime_max_steps")
        lifetime_cost_expr = (
            "lifetime_max_cost_usd"
            if "lifetime_max_cost_usd" in goal_columns
            else "NULL AS lifetime_max_cost_usd")
        order_expr = ("substr(updated_at, 1, 32) DESC, goal_id"
                      if "updated_at" in goal_columns else "goal_id")
        goal_rows = pool.query(
            state_db,
            "SELECT goal_id, substr(title, 1, 60) AS title, "
            "substr(status, 1, 20) AS status, max_steps, "
            f"{max_cost_expr}, {lifetime_steps_expr}, "
            f"{lifetime_cost_expr} FROM agent_goals "
            f"ORDER BY {order_expr} LIMIT ?",
            (MAX_GOALS_FETCH + 1,))
        fetched = goal_rows[:MAX_GOALS_FETCH]
        truncated = goal_count > len(fetched)
        # 去重（无 PK 的损坏库）：同一 goal_id 只计一次并标注。
        seen: set = set()
        unique_rows = []
        duplicate = False
        for row in fetched:
            raw_id = row.get("goal_id")
            key = (type(raw_id).__name__, raw_id)
            try:
                hash(key)
            except TypeError:
                raise _SourceError("partial", "InvalidGoalId")
            if key in seen:
                duplicate = True
                continue
            seen.add(key)
            unique_rows.append(row)
        caps: dict = {}
        for row in unique_rows:
            raw_id = row.get("goal_id")
            if isinstance(raw_id, (str, bytes)) and len(
                    raw_id) > MAX_GOAL_ID_CHARS:
                raise _SourceError("partial", "GoalIdTooLong")
            caps[(type(raw_id).__name__, raw_id)] = _goal_caps(row)
        usage: dict = {key: [0, Decimal("0")] for key in caps}
        legacy_units = False
        if unique_rows:
            stage = 2
            step_columns = pool.columns(state_db, "goal_steps")
            if not {"goal_id", "cost_usd"}.issubset(step_columns):
                raise _SourceError("partial", "MissingColumn",
                                   "goal_steps")
            if "units" in step_columns:
                units_expr = (
                    f"CASE WHEN typeof(units) = 'integer' "
                    f"AND units BETWEEN 1 AND {MAX_STEP_UNITS} "
                    f"THEN units ELSE {MAX_STEP_UNITS} END")
            else:
                # 旧库无 units 列：每行按 1 步计并标注 partial，
                # 不冒充执法口径。
                units_expr = "1"
                legacy_units = True
            ids = [row.get("goal_id") for row in unique_rows]
            rows_seen = 0
            for start in range(0, len(ids), 200):
                chunk = ids[start:start + 200]
                placeholders = ",".join("?" for _ in chunk)
                with closing(pool.iterate(
                        state_db,
                        "SELECT goal_id, "
                        f"{units_expr} AS units, "
                        "substr(CAST(cost_usd AS TEXT), 1, 64) "
                        "AS cost_usd, typeof(cost_usd) AS cost_type, "
                        "CASE WHEN length(CAST(cost_usd AS TEXT)) "
                        "> 64 THEN 1 ELSE 0 END AS cost_too_long "
                        "FROM goal_steps "
                        f"WHERE goal_id IN ({placeholders})",
                        tuple(chunk))) as used_rows:
                    for used in used_rows:
                        rows_seen += 1
                        if rows_seen > MAX_USAGE_ROWS:
                            raise _SourceError(
                                "partial", "UsageRowLimitExceeded")
                        key = (type(used.get("goal_id")).__name__,
                               used.get("goal_id"))
                        entry = usage.get(key)
                        if entry is None:
                            continue
                        entry[0] += _count(used.get("units"))
                        cap_cost = caps[key][1]
                        # 非法成本全额计：按该目标上限，cap=0 时按
                        # 终身硬顶大值 fail-closed，绝不计 0。
                        full = cap_cost if cap_cost > 0 else \
                            LIFETIME_MAX_COST_HARD_CAP
                        if used.get("cost_type") == "blob" or \
                                used.get("cost_too_long"):
                            entry[1] += full
                            continue
                        value = _parse_decimal(used.get("cost_usd"))
                        if value is None or value < 0:
                            entry[1] += full
                        else:
                            entry[1] += min(value, full)
    except _SourceError as exc:
        health["budget"] = _health_entry(
            "partial" if stage else exc.status, exc.error,
            exc.note or ("budget_usage_unavailable"
                         if stage >= 2 else None),
            state_db.name, pool.is_symlink(state_db))
        return None
    goals = []
    for row in unique_rows:
        key = (type(row.get("goal_id")).__name__, row.get("goal_id"))
        cap_steps, cap_cost = caps[key]
        steps_used, cost_used = usage[key]
        ratios = [r for r in (_ratio(steps_used, cap_steps),
                              _ratio(cost_used, cap_cost))
                  if r is not None]
        goals.append({
            "goal_id": _clean_label(row.get("goal_id"), 40),
            "title": _clean_label(row.get("title"), 60)
            or "未命名目标",
            "status": _clean_label(row.get("status"), 20),
            "steps_used": _count(steps_used),
            "steps_cap": cap_steps,
            "cost_used_usd": round(float(cost_used), 4),
            "cost_cap_usd": round(float(cap_cost), 4),
            "utilization": round(max(ratios), 4) if ratios else None})
    goals.sort(key=lambda g: (-(g["utilization"] or 0), g["goal_id"]))
    notes = []
    if truncated:
        notes.append("goals_truncated")
    if legacy_units:
        notes.append("legacy_schema_no_units")
    if duplicate:
        notes.append("duplicate_goal_ids")
    health["budget"] = _health_entry(
        "partial" if notes else "ok",
        note=",".join(notes) if notes else None,
        source=state_db.name, symlink=pool.is_symlink(state_db))
    return {
        "goals": goals[:TOP_GOALS],
        "goal_count": goal_count,
        "fetched_count": len(unique_rows),
        "shown_count": min(len(goals), TOP_GOALS),
        "truncated": truncated,
        "partial": bool(notes),
        "total_steps_used": sum(g["steps_used"] for g in goals),
        "total_cost_used_usd": round(
            sum(g["cost_used_usd"] for g in goals), 4),
        "near_limit": sum(1 for g in goals
                          if (g["utilization"] or 0) >= 0.8),
        "exhausted": sum(1 for g in goals
                         if (g["utilization"] or 0) >= 1.0),
    }


def detect_trend_anomalies(series: list[dict], metric: str,
                           value_key: str = "value",
                           z_threshold: float = 3.5) -> list[dict]:
    """趋势异常标注：中位数/MAD 稳健 z 分数检出尖峰与骤降。

    纯函数、只标注不处置；输入有界（上限 MAX_ANOMALY_INPUT，
    非 dict 条目容错跳过），样本 <5 或 MAD 为 0 时用均值绝对
    偏差兜底，仍无法判定则不标注（不编造异常）。"""
    if not isinstance(series, (list, tuple)):
        return []
    metric = _clean_label(metric, 40) or "指标"
    try:
        threshold = float(z_threshold)
    except (TypeError, ValueError, OverflowError):
        threshold = 3.5
    if not math.isfinite(threshold) or threshold <= 0:
        threshold = 3.5
    threshold = min(threshold, 100.0)
    points = []
    for entry in series[:MAX_ANOMALY_INPUT]:
        if not isinstance(entry, dict):
            continue
        value = entry.get(value_key)
        if isinstance(value, bool) or value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number) and abs(number) <= 1e12:
            points.append((_clean_label(entry.get("date"), 32),
                           number))
    if len(points) < 5:
        return []
    values = [v for _, v in points]
    median = statistics.median(values)
    deviations = [abs(v - median) for v in values]
    scale = statistics.median(deviations) * 1.4826
    if scale <= 0:
        scale = (sum(deviations) / len(deviations)) * 1.2533
    if scale <= 0 or not math.isfinite(scale):
        return []
    anomalies = []
    for date, value in points:
        z = (value - median) / scale
        if abs(z) >= threshold:
            anomalies.append({
                "date": date, "metric": metric,
                "kind": "spike" if z > 0 else "drop",
                "value": round(value, 4),
                "baseline_median": round(median, 4),
                "robust_z": round(z, 2),
                "note": (f"{date} {metric}"
                         f"{'异常尖峰' if z > 0 else '异常骤降'}"
                         f"（值 {value:g}，基线中位数 {median:g}）")})
    return anomalies[:MAX_ANOMALIES]


def _anomalies(daily, memory, performance) -> list[dict]:
    found: list[dict] = []
    daily = [d for d in (daily or []) if isinstance(d, dict)]
    found += detect_trend_anomalies(
        [{"date": d.get("date"), "value": d.get("total")}
         for d in daily], "每日任务量")
    found += detect_trend_anomalies(
        [{"date": d.get("date"), "value": d.get("completed")}
         for d in daily], "每日完成量")
    if isinstance(memory, dict):
        found += detect_trend_anomalies(
            [{"date": p.get("date"), "value": p.get("added")}
             for p in memory.get("points", [])
             if isinstance(p, dict)], "每日新增记忆")
    if isinstance(performance, dict):
        found += detect_trend_anomalies(
            [{"date": p.get("date"), "value": p.get("success_rate")}
             for p in performance.get("daily", [])
             if isinstance(p, dict)], "每日成功率")
    found.sort(key=lambda a: (a["date"], a["metric"]))
    return found[:MAX_ANOMALIES]


def collect_visualization(data_dir: Path | None = None,
                          days: int = DEFAULT_DAYS,
                          now: datetime | None = None) -> dict:
    """全部图表聚合；逐源降级，缺失源对应字段为 None/空。

    返回 ``source_health``：每源 status（ok|missing|corrupt|
    partial）+ error 类型 + note（回退/截断/部分失败口径），
    DB 文件为 symlink 时显式标注 symlink=True。
    """
    try:
        data_dir = Path(data_dir) if data_dir else Path("data")
    except (TypeError, ValueError):
        data_dir = Path("data")
    if isinstance(days, bool):
        days = DEFAULT_DAYS
    try:
        days = int(days)
    except (TypeError, ValueError, OverflowError):
        days = DEFAULT_DAYS
    days = max(1, min(days, MAX_DAYS))
    if not isinstance(now, datetime):
        now = datetime.now().astimezone()
    dates = _date_window(days, now)
    state_db = data_dir / "agent_state.sqlite3"
    health: dict[str, dict] = {}

    def _guard(key, fn):
        """逐源 try：单源意外异常只降级该源并标注错误类型。"""
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - 单源降级
            health.setdefault(key, _health_entry(
                "corrupt", type(exc).__name__, "source_failed"))
            if health[key]["status"] == "ok":
                health[key] = _health_entry(
                    "corrupt", type(exc).__name__, "source_failed")
            return None

    with _DbPool() as pool:
        daily = _guard("daily_tasks", lambda: _daily_tasks(
            pool, state_db, dates, health))
        success = _guard("success", lambda: _success(
            pool, state_db, health))
        tools = _guard("tool_distribution", lambda: _tool_distribution(
            pool, data_dir, state_db, health))
        activity = _guard("activity", lambda: _activity(
            pool, state_db, data_dir, dates, health))
        memory = _guard("memory_growth", lambda: _memory_growth(
            pool, data_dir / "agent_memory.sqlite3", dates, health))
        collaboration = _guard(
            "collaboration",
            lambda: _collaboration(pool, state_db, dates, health))
        budget = _guard("budget", lambda: _budget(
            pool, state_db, health))
    performance = _guard("performance", lambda: _performance(
        daily, collaboration, health))
    anomalies = _guard("anomalies", lambda: _anomalies(
        daily, memory, performance)) or []
    health.setdefault("anomalies", _health_entry("ok"))
    return {
        "available": any(part is not None for part in
                         (daily, success, tools, activity, memory,
                          collaboration, budget)),
        "days": days,
        "daily_tasks": daily or [],
        "success": success,
        "tool_distribution": tools,
        "activity": activity,
        "memory_growth": memory,
        "collaboration": collaboration,
        "performance": performance,
        "budget": budget,
        "anomalies": anomalies,
        "source_health": health,
        "degraded": any(entry.get("status") != "ok"
                        for entry in health.values()),
        "home_sparkline": {
            "label": f"近 {days} 天每日完成",
            "dates": dates,
            "daily_completed": [_count(entry.get("completed"))
                                for entry in (daily or [])
                                if isinstance(entry, dict)],
        },
    }
