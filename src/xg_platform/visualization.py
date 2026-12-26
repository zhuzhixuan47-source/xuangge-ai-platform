"""数据可视化聚合：任务/工具/活动/记忆的只读统计（零成本、离线）。

供仪表盘（tools/dashboard.py）与本地控制台（local_console）共用：
按日完成量、成功率、工具调用分布、近 7 天 × 24 小时活动热力、
记忆增长曲线、首页迷你趋势。全部只读查询本地 SQLite，逐源降级：
某个库缺失/损坏只让对应图表为空并记录错误类型，绝不编造数据、
绝不拖垮整页。所有计数在 Python 侧钳制为非负 int，标签原样返回
由渲染层转义（防存储型 XSS）。
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

MAX_DAYS = 90
DEFAULT_DAYS = 14
HEATMAP_DAYS = 7
TOP_TOOLS = 8


def _count(value) -> int:
    """Coerce an untrusted stored count to a non-negative int."""
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(number, 10 ** 9))


def _ro_query(db_path: Path, query: str, params: tuple = ()):
    """Read-only sqlite query; None when DB/table missing or corrupt."""
    if not Path(db_path).is_file():
        return None
    try:
        with closing(sqlite3.connect(
                f"file:{db_path}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(query, params)]
    except sqlite3.Error:
        return None


def _date_window(days: int, now: datetime) -> list[str]:
    today = now.date()
    return [(today - timedelta(days=offset)).isoformat()
            for offset in range(days - 1, -1, -1)]


def _daily_tasks(state_db: Path, dates: list[str]):
    rows = _ro_query(
        state_db,
        "SELECT substr(created_at, 1, 10) AS day, status, "
        "COUNT(*) AS n FROM agent_tasks "
        "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
        "GROUP BY day, status",
        (dates[0], dates[-1]))
    if rows is None:
        return None
    by_day = {day: {"date": day, "completed": 0, "failed": 0,
                    "other": 0, "total": 0} for day in dates}
    for row in rows:
        entry = by_day.get(str(row.get("day") or ""))
        if entry is None:
            continue
        n = _count(row.get("n"))
        status = str(row.get("status") or "")
        key = status if status in ("completed", "failed") else "other"
        entry[key] += n
        entry["total"] += n
    return [by_day[day] for day in dates]


def _success(state_db: Path):
    rows = _ro_query(
        state_db,
        "SELECT status, COUNT(*) AS n FROM agent_tasks GROUP BY status")
    if rows is None:
        return None
    total = completed = failed = 0
    for row in rows:
        n = _count(row.get("n"))
        total += n
        if row.get("status") == "completed":
            completed += n
        elif row.get("status") == "failed":
            failed += n
    return {"total": total, "completed": completed, "failed": failed,
            "other": total - completed - failed,
            "rate": (completed / total) if total else None}


def _tool_distribution(data_dir: Path, state_db: Path):
    """Tool call distribution; audit DB first, task records fallback."""
    for name in ("tool_audit.sqlite3", "audit.sqlite3"):
        rows = _ro_query(
            data_dir / name,
            "SELECT tool_id, COUNT(*) AS n FROM tool_audit "
            "GROUP BY tool_id ORDER BY n DESC, tool_id LIMIT 64")
        if rows is not None:
            return _shape_tools(rows, "tool_audit")
    rows = _ro_query(
        state_db,
        "SELECT tool_id, COUNT(*) AS n FROM agent_tasks "
        "WHERE tool_id IS NOT NULL AND tool_id != '' "
        "GROUP BY tool_id ORDER BY n DESC, tool_id LIMIT 64")
    if rows is None:
        return None
    return _shape_tools(rows, "agent_tasks")


def _shape_tools(rows: list[dict], source: str) -> dict:
    entries = [{"tool_id": str(row.get("tool_id") or "未知工具")[:80],
                "count": _count(row.get("n"))} for row in rows]
    entries = [e for e in entries if e["count"] > 0]
    total = sum(e["count"] for e in entries)
    top = entries[:TOP_TOOLS]
    rest = sum(e["count"] for e in entries[TOP_TOOLS:])
    if rest:
        top.append({"tool_id": "其他", "count": rest})
    for entry in top:
        entry["share"] = (entry["count"] / total) if total else 0.0
    return {"source": source, "total": total, "tools": top}


def _activity(state_db: Path, data_dir: Path, dates: list[str]):
    """近 HEATMAP_DAYS 天 × 24 小时活动（任务 + 工具调用）。"""
    heat_dates = dates[-HEATMAP_DAYS:]
    grid = {day: [0] * 24 for day in heat_dates}
    found = False
    task_rows = _ro_query(
        state_db,
        "SELECT substr(created_at, 1, 10) AS day, "
        "substr(created_at, 12, 2) AS hour, COUNT(*) AS n "
        "FROM agent_tasks "
        "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
        "GROUP BY day, hour",
        (heat_dates[0], heat_dates[-1]))
    if task_rows is not None:
        found = True
        _fill_grid(grid, task_rows)
    for name in ("tool_audit.sqlite3", "audit.sqlite3"):
        tool_rows = _ro_query(
            data_dir / name,
            "SELECT substr(at, 1, 10) AS day, "
            "substr(at, 12, 2) AS hour, COUNT(*) AS n "
            "FROM tool_audit "
            "WHERE substr(at, 1, 10) BETWEEN ? AND ? "
            "GROUP BY day, hour",
            (heat_dates[0], heat_dates[-1]))
        if tool_rows is not None:
            found = True
            _fill_grid(grid, tool_rows)
            break
    if not found:
        return None
    hourly = [sum(grid[day][hour] for day in heat_dates)
              for hour in range(24)]
    return {
        "dates": heat_dates,
        "grid": [grid[day] for day in heat_dates],
        "hourly": [{"hour": hour, "count": hourly[hour]}
                   for hour in range(24)],
        "max": max(hourly + [max(row) for row in grid.values()] + [0]),
        "total": sum(hourly),
    }


def _fill_grid(grid: dict, rows: list[dict]) -> None:
    for row in rows:
        day = str(row.get("day") or "")
        if day not in grid:
            continue
        try:
            hour = int(str(row.get("hour") or ""))
        except ValueError:
            continue
        if 0 <= hour <= 23:
            grid[day][hour] += _count(row.get("n"))


def _memory_growth(memory_db: Path, dates: list[str]):
    baseline_rows = _ro_query(
        memory_db,
        "SELECT COUNT(*) AS n FROM agent_memories "
        "WHERE substr(created_at, 1, 10) < ?",
        (dates[0],))
    daily_rows = _ro_query(
        memory_db,
        "SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS n "
        "FROM agent_memories "
        "WHERE substr(created_at, 1, 10) BETWEEN ? AND ? "
        "GROUP BY day",
        (dates[0], dates[-1]))
    if baseline_rows is None or daily_rows is None:
        return None
    added = {str(row.get("day") or ""): _count(row.get("n"))
             for row in daily_rows}
    cumulative = _count(baseline_rows[0]["n"]) if baseline_rows else 0
    points = []
    for day in dates:
        cumulative += added.get(day, 0)
        points.append({"date": day, "added": added.get(day, 0),
                       "cumulative": cumulative})
    return {"baseline": points[0]["cumulative"] - points[0]["added"],
            "total": cumulative, "points": points}


def collect_visualization(data_dir: Path | None = None,
                          days: int = DEFAULT_DAYS,
                          now: datetime | None = None) -> dict:
    """全部图表聚合；逐源降级，缺失源对应字段为 None/空。"""
    data_dir = Path(data_dir) if data_dir else Path("data")
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = DEFAULT_DAYS
    days = max(1, min(days, MAX_DAYS))
    now = now or datetime.now().astimezone()
    dates = _date_window(days, now)
    state_db = data_dir / "agent_state.sqlite3"

    daily = _daily_tasks(state_db, dates)
    success = _success(state_db)
    tools = _tool_distribution(data_dir, state_db)
    activity = _activity(state_db, data_dir, dates)
    memory = _memory_growth(data_dir / "agent_memory.sqlite3", dates)
    return {
        "available": any(part is not None for part in
                         (daily, success, tools, activity, memory)),
        "days": days,
        "daily_tasks": daily or [],
        "success": success,
        "tool_distribution": tools,
        "activity": activity,
        "memory_growth": memory,
        "home_sparkline": {
            "label": f"近 {days} 天每日完成",
            "dates": dates,
            "daily_completed": [entry["completed"]
                                for entry in (daily or [])],
        },
    }
