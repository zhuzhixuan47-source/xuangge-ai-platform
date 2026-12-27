"""历史指标快照 + 智能体拓扑聚合（仪表盘/控制台趋势与拓扑数据源）。

零成本、离线：快照落 ``data/agent_state.sqlite3`` 的
``metric_snapshots`` 表，供仪表盘/控制台画健康分、任务成功率、
审计通过率趋势。采集钩子挂在 health/evaluate（以及仪表盘生成）：
每次运行落一条（默认 60 秒节流防刷屏，保留最近 2000 条）。
只记聚合数字，绝不记凭据/正文；数值全部有限性校验+钳制，
损坏/缺失数据源降级为 None/空，不崩溃、不伪造。

拓扑 ``collect_topology`` 只读注册表：总经理居中派单、专业智能体
环绕执行、审计员独立复核，边带关系标签；注册表损坏降级为空。
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MAX_SNAPSHOTS = 2000
DEFAULT_MIN_INTERVAL_SECONDS = 60
MAX_TREND_POINTS = 240
_SOURCES = ("health", "evaluate", "dashboard", "console", "manual")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metric_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at TEXT NOT NULL,
    source TEXT NOT NULL,
    health_score REAL,
    health_status TEXT,
    task_success_rate REAL,
    audit_pass_rate REAL,
    tasks_total INTEGER,
    tasks_completed INTEGER,
    goals_completed INTEGER,
    memory_total INTEGER,
    alerts_unacknowledged INTEGER
)"""

_COLUMNS = ("id", "captured_at", "source", "health_score",
            "health_status", "task_success_rate", "audit_pass_rate",
            "tasks_total", "tasks_completed", "goals_completed",
            "memory_total", "alerts_unacknowledged")

_ROLE_LABELS = {"commander": "总经理", "engineering": "研发工程",
                "safety_supervisor": "审计员"}


def _finite(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _clamp(value, low: float, high: float) -> float | None:
    number = _finite(value)
    if number is None:
        return None
    return round(min(high, max(low, number)), 4)


def _count(value) -> int | None:
    number = _finite(value)
    if number is None or number < 0:
        return None
    return int(number)


def _snapshot_values(health: dict | None,
                     evaluation: dict | None) -> dict:
    health = health if isinstance(health, dict) else {}
    evaluation = evaluation if isinstance(evaluation, dict) else {}
    tasks = evaluation.get("tasks") or {}
    audit = evaluation.get("audit") or {}
    goals = evaluation.get("goals") or {}
    memory = evaluation.get("memory") or {}
    alerts = health.get("alerts") or {}
    status = health.get("status")
    return {
        "health_score": _clamp(health.get("score"), 0, 100),
        "health_status": status if status in (
            "healthy", "degraded", "critical", "unknown") else None,
        "task_success_rate": _clamp(tasks.get("success_rate"), 0, 1),
        "audit_pass_rate": _clamp(audit.get("pass_rate"), 0, 1),
        "tasks_total": _count(tasks.get("total")),
        "tasks_completed": _count(tasks.get("completed")),
        "goals_completed": _count(goals.get("completed")),
        "memory_total": _count(memory.get("total")),
        "alerts_unacknowledged": _count(alerts.get("unacknowledged")),
    }


def record_metric_snapshot(
        data_dir: str | Path, *, source: str = "manual",
        health: dict | None = None, evaluation: dict | None = None,
        root: str | Path | None = None,
        min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS,
        now: datetime | None = None) -> dict:
    """落一条指标快照；节流期内跳过。返回 {recorded, reason, snapshot}。

    health/evaluation 未传时现场聚合（只读）；采集失败抛错由调用方
    决定（钩子用 safe_record_metric_snapshot 吞错不拖垮主流程）。
    """
    if source not in _SOURCES:
        raise ValueError(f"未知快照来源: {source}")
    data_dir = Path(data_dir)
    if health is None:
        from .observability import collect_health
        health = collect_health(
            Path(root) if root else ROOT, data_dir)
    if evaluation is None:
        from .agent_improvement import collect_evaluation
        evaluation = collect_evaluation(data_dir)
    values = _snapshot_values(health, evaluation)
    stamp = (now or datetime.now(timezone.utc)).astimezone(
        timezone.utc)
    data_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(
            data_dir / "agent_state.sqlite3", timeout=30,
            isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        db.execute(_SCHEMA)
        last = db.execute(
            "SELECT captured_at FROM metric_snapshots "
            "ORDER BY id DESC LIMIT 1").fetchone()
        if last is not None and min_interval_seconds > 0:
            try:
                last_at = datetime.fromisoformat(last["captured_at"])
            except ValueError:
                last_at = None
            if last_at is not None:
                if last_at.tzinfo is None:
                    last_at = last_at.replace(tzinfo=timezone.utc)
                if (stamp - last_at).total_seconds() \
                        < min_interval_seconds:
                    db.rollback()
                    return {"recorded": False, "reason": "throttled",
                            "snapshot": None}
        cursor = db.execute(
            "INSERT INTO metric_snapshots (captured_at, source,"
            " health_score, health_status, task_success_rate,"
            " audit_pass_rate, tasks_total, tasks_completed,"
            " goals_completed, memory_total, alerts_unacknowledged)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (stamp.isoformat(), source, values["health_score"],
             values["health_status"], values["task_success_rate"],
             values["audit_pass_rate"], values["tasks_total"],
             values["tasks_completed"], values["goals_completed"],
             values["memory_total"], values["alerts_unacknowledged"]))
        db.execute(
            "DELETE FROM metric_snapshots WHERE id NOT IN "
            "(SELECT id FROM metric_snapshots ORDER BY id DESC "
            "LIMIT ?)", (MAX_SNAPSHOTS,))
        row = db.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM metric_snapshots "
            "WHERE id = ?", (cursor.lastrowid,)).fetchone()
        db.commit()
    return {"recorded": True, "reason": "ok",
            "snapshot": dict(row) if row else None}


def safe_record_metric_snapshot(data_dir: str | Path, **kwargs) -> dict:
    """钩子版：采集失败只返回 recorded=False，绝不拖垮主流程。"""
    try:
        return record_metric_snapshot(data_dir, **kwargs)
    except Exception as exc:  # 快照是旁路观测，不是主流程
        return {"recorded": False,
                "reason": f"error:{type(exc).__name__}",
                "snapshot": None}


def collect_trends(data_dir: str | Path,
                   limit: int = 60) -> dict:
    """只读趋势点（时间升序）；缺失/损坏降级为空，不建表不写库。"""
    limit = max(1, min(int(limit or 60), MAX_TREND_POINTS))
    path = Path(data_dir) / "agent_state.sqlite3"
    empty = {"available": False, "points": [], "count": 0,
             "latest": None}
    if not path.is_file():
        return empty
    try:
        with closing(sqlite3.connect(
                Path(path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(r) for r in db.execute(
                f"SELECT {', '.join(_COLUMNS)} FROM metric_snapshots "
                "ORDER BY id DESC LIMIT ?", (limit,))]
            total = db.execute(
                "SELECT COUNT(*) FROM metric_snapshots").fetchone()[0]
    except sqlite3.Error:
        return empty
    points = []
    for row in reversed(rows):
        points.append({
            "captured_at": str(row.get("captured_at") or ""),
            "source": str(row.get("source") or ""),
            "health_score": _clamp(row.get("health_score"), 0, 100),
            "health_status": row.get("health_status")
            if row.get("health_status") in (
                "healthy", "degraded", "critical", "unknown") else None,
            "task_success_rate": _clamp(
                row.get("task_success_rate"), 0, 1),
            "audit_pass_rate": _clamp(row.get("audit_pass_rate"), 0, 1),
            "tasks_total": _count(row.get("tasks_total")),
            "tasks_completed": _count(row.get("tasks_completed")),
            "goals_completed": _count(row.get("goals_completed")),
            "memory_total": _count(row.get("memory_total")),
            "alerts_unacknowledged": _count(
                row.get("alerts_unacknowledged")),
        })
    return {"available": bool(points), "points": points,
            "count": int(total or 0),
            "latest": points[-1] if points else None}


def collect_topology(root: str | Path | None = None,
                     registry_path: str | Path | None = None) -> dict:
    """智能体角色拓扑（节点+关系边）；注册表损坏降级为空。"""
    root = Path(root) if root else ROOT
    try:
        from .registry import load_registry
        agents = load_registry(
            Path(registry_path) if registry_path
            else root / "config" / "agents.json")
    except Exception as exc:  # 损坏降级，不崩溃
        return {"available": False, "nodes": [], "edges": [],
                "error": type(exc).__name__}
    nodes = []
    for agent in agents.values():
        kind = ("commander" if agent.id == "commander" else
                "auditor" if agent.id == "safety_supervisor" else
                "specialist")
        nodes.append({
            "id": agent.id, "name": agent.name,
            "role": _ROLE_LABELS.get(agent.id, "专业智能体"),
            "kind": kind, "mode": agent.mode,
            "enabled": bool(agent.enabled),
            "permissions": list(agent.permissions),
        })
    ids = {node["id"] for node in nodes}
    edges = []
    for node in nodes:
        if node["kind"] == "specialist" and "commander" in ids:
            edges.append({"from": "commander", "to": node["id"],
                          "label": "派单"})
        if node["kind"] == "specialist" \
                and "safety_supervisor" in ids:
            edges.append({"from": node["id"],
                          "to": "safety_supervisor", "label": "复核"})
    if "commander" in ids and "safety_supervisor" in ids:
        edges.append({"from": "commander", "to": "safety_supervisor",
                      "label": "送审"})
        edges.append({"from": "safety_supervisor", "to": "commander",
                      "label": "裁决"})
    return {"available": bool(nodes), "nodes": nodes, "edges": edges,
            "error": None}
