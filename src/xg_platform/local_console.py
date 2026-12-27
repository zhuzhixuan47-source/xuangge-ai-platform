"""本地 Web 控制台：只读展示 + 受控操作（127.0.0.1 only，零成本）。

这是独立的本地控制台，**不是**生产 Guardian Listener：默认不自启，
由 ``tools/console.py`` 手动运行，Ctrl+C 即停。不安装 SCM 服务，
不发任何外部网络请求，不降低任何安全门槛。

安全边界（全部 fail-closed）：
- 仅绑定 ``127.0.0.1``（构造时硬校验，拒绝 0.0.0.0/局域网地址），
  绝不对外；Host 头必须为 127.0.0.1/localhost（防 DNS rebinding）。
- token 鉴权：启动时随机生成（或显式注入），打印一次；API 请求须带
  ``X-XG-Token`` 头（或 ``Authorization: Bearer``），常数时间比较；
  无 token / 错 token 一律 401 且不返回任何平台数据。
- CSRF 防护：所有写接口（POST）除 token 外还须带自定义头
  ``X-XG-Console: 1``（跨站表单无法伪造），Origin 存在时必须同源；
  请求体上限 64KB 且必须为 JSON 对象。
- 受控操作不绕过既有安全门：对话走 ``AgentChatService``（写意图
  拦截、ticket/审计、审批门不变）；告警确认走 ``AlertStore``；
  审批批准/拒绝走 ``WriteApprovalGate.decide``（与 CLI 同口径，
  批准仅作决定，执行仍由智能体工具一次性完成），且须二次确认
  （请求体 ``confirm: true``，页面先弹确认框）。
- 审计分离：只读接口与写接口分别记 ``console_audit`` 表
  （kind=read/write/auth_rejected），带哈希链纳入
  ``observability.AUDIT_CHAINS`` 统一校验；审计不记录 token，
  对话正文只记长度与 sha256 前缀，不落原文。审计写失败不
  静默：写接口响应标注 ``audit_failed``（页面返回 503）。
  bad Host/坏 token/CSRF 共用失败限流池，超限 429 且不再
  逐条记审计（采样），防审计库被洪泛填满。
- 审计保留（R4 M8）：console_audit 超上限整库轮转归档
  （console_audit-archive-*.sqlite3，链在归档内完整可验），
  新库从 genesis 重起，归档份数有界、超限删最旧。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import threading
import uuid
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[2]
BIND_HOST = "127.0.0.1"
MAX_BODY_BYTES = 64 * 1024
MAX_CHAT_CHARS = 4000
SOCKET_TIMEOUT_SECONDS = 30
MAX_AUDIT_ENDPOINT_CHARS = 200
TOKEN_HEADER = "X-XG-Token"
CSRF_HEADER = "X-XG-Console"
CONSOLE_AUDIT_FIELDS = ("audit_id", "at", "kind", "endpoint",
                        "status", "detail")


class ConsoleError(ValueError):
    """控制台配置/请求错误（fail-closed）。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ 审计
CONSOLE_AUDIT_MAX_ROWS = 10_000
CONSOLE_AUDIT_MAX_ARCHIVES = 5


def _clean_audit_text(value, limit: int) -> str:
    text = str(value).encode("utf-8", "replace").decode()
    cleaned = "".join(
        ch if ch.isprintable() else "�" for ch in text)
    return cleaned[:limit]


class ConsoleAudit:
    """控制台接口审计（data/console_audit.sqlite3，哈希链）。

    保留策略（R4 M8）：行数达 max_rows 时整库文件轮转为
    console_audit-archive-<时间>-<随机>.sqlite3 后新建空库。
    口径：归档内哈希链完整（seq 从 1、genesis 起，可用
    observability.verify_chain 独立校验），现行库同样从
    genesis 起链，verify_audit_chains 校验现行库不因轮转
    误报断链；归档保留最近 max_archives 份，超限删最旧
    （审计历史有界，删除即按保留策略到期）。不做删行修剪，
    避免把链剪断后无法区分篡改与保留。
    """

    def __init__(self, db_path: str | Path, *,
                 max_rows: int = CONSOLE_AUDIT_MAX_ROWS,
                 max_archives: int = CONSOLE_AUDIT_MAX_ARCHIVES):
        if type(max_rows) is not int or not 10 <= max_rows <= 1_000_000:
            raise ConsoleError("console audit max_rows out of range")
        if type(max_archives) is not int \
                or not 0 <= max_archives <= 100:
            raise ConsoleError("console audit max_archives out of range")
        self.db_path = Path(db_path)
        self.max_rows = max_rows
        self.max_archives = max_archives
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        from .observability import ensure_chain_columns
        with closing(sqlite3.connect(self.db_path,
                                     isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS console_audit (
                    audit_id TEXT PRIMARY KEY, at TEXT NOT NULL,
                    kind TEXT NOT NULL, endpoint TEXT NOT NULL,
                    status INTEGER NOT NULL, detail TEXT NOT NULL)""")
            ensure_chain_columns(db, "console_audit",
                                 CONSOLE_AUDIT_FIELDS)
            db.commit()

    def _row_count(self) -> int:
        with closing(sqlite3.connect(
                Path(self.db_path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True,
                timeout=30)) as db:
            row = db.execute(
                "SELECT COUNT(*) FROM console_audit").fetchone()
            return int(row[0]) if row else 0

    def _rotate_archive(self) -> None:
        """整库轮转归档并新建空库（调用方持锁）。"""
        stamp = _now().strftime("%Y%m%d-%H%M%S")
        archive = self.db_path.with_name(
            f"console_audit-archive-{stamp}-"
            f"{uuid.uuid4().hex[:8]}.sqlite3")
        self.db_path.replace(archive)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = self.db_path.with_name(
                self.db_path.name + suffix)
            if sidecar.exists():
                sidecar.replace(
                    archive.with_name(archive.name + suffix))
        self._ensure_schema()
        archives = sorted(
            self.db_path.parent.glob(
                "console_audit-archive-*.sqlite3"),
            key=lambda p: (p.stat().st_mtime, p.name))
        excess = len(archives) - self.max_archives
        for old in archives[:excess] if excess > 0 else []:
            try:
                old.unlink()
                for suffix in ("-wal", "-shm", "-journal"):
                    old.with_name(old.name + suffix).unlink(
                        missing_ok=True)
            except OSError:
                pass  # 归档修剪失败不拖垮审计写入

    def record(self, *, kind: str, endpoint: str, status: int,
               detail: str = "") -> bool:
        """记一条审计，返回是否成功（R4 M8：失败不静默，
        调用方须在响应标注 audit_failed 或返回 503）。"""
        from .observability import chain_values
        if kind not in ("read", "write", "auth_rejected"):
            kind = "read"
        audit_id = str(uuid.uuid4())
        stamp = _now().isoformat()
        endpoint = _clean_audit_text(endpoint, MAX_AUDIT_ENDPOINT_CHARS)
        detail = _clean_audit_text(detail, 500)
        try:
            with self._lock:
                if self._row_count() >= self.max_rows:
                    self._rotate_archive()
                with closing(sqlite3.connect(
                        self.db_path, timeout=30,
                        isolation_level=None)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    seq, prev_hash, row_hash = chain_values(
                        db, "console_audit", {
                            "audit_id": audit_id, "at": stamp,
                            "kind": kind, "endpoint": endpoint,
                            "status": int(status), "detail": detail})
                    db.execute(
                        "INSERT INTO console_audit (audit_id, at, kind,"
                        " endpoint, status, detail, chain_seq, prev_hash,"
                        " row_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (audit_id, stamp, kind, endpoint, int(status),
                         detail, seq, prev_hash, row_hash))
                    db.commit()
            return True
        except Exception:
            return False

    def recent(self, limit: int = 20) -> list[dict]:
        try:
            with closing(sqlite3.connect(
                    Path(self.db_path).expanduser().resolve()
                        .as_uri() + "?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                return [dict(r) for r in db.execute(
                    "SELECT at, kind, endpoint, status, detail "
                    "FROM console_audit ORDER BY chain_seq DESC "
                    "LIMIT ?", (limit,))]
        except sqlite3.Error:
            return []


# -------------------------------------------------------------- 数据聚合
def _ro_query(db_path: Path, query: str, params: tuple = ()):
    if not Path(db_path).is_file():
        return None
    try:
        with closing(sqlite3.connect(
                Path(db_path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(query, params)]
    except sqlite3.Error:
        return None


def collect_overview(root: Path | None = None,
                     data_dir: Path | None = None, *,
                     enable_local_model: bool = False,
                     local_model: str = "llama3.1") -> dict:
    """控制台总览：复用现有聚合函数，逐项降级不崩溃。"""
    root = Path(root) if root else ROOT
    data_dir = Path(data_dir) if data_dir else root / "data"

    def _safe(fn, fallback):
        try:
            return fn()
        except Exception as exc:  # 单项损坏降级，不拖垮整页
            result = dict(fallback)
            result["error"] = type(exc).__name__
            return result

    from .agent_chat import pending_approvals
    from .agent_improvement import collect_evaluation
    from .local_assistant import local_model_status
    from .automation_rules import collect_rules
    from .metrics_history import collect_topology, collect_trends
    from .observability import collect_alerts, collect_health
    from .plugins import collect_plugins
    from .scheduler_setup import collect_scheduler_health
    from .skills import collect_skill_rows
    from .daily_utility import (build_morning_briefing,
                                list_templates, ro_rows_state)
    from .task_queue import collect_queue
    from .visualization import collect_visualization

    def _skills():
        return collect_skill_rows(root / "skills", data_dir=data_dir)

    state_db = data_dir / "agent_state.sqlite3"
    # 任务详情抽屉字段（摘要/产出预览有界截断）；旧库缺列时
    # 回退基础字段，不让详情升级拖垮整页聚合。
    # v1.1 数据真实化复核：数据源三态（ok/uninitialized/
    # unavailable）。缺库缺表=尚无记录（空状态诚实）；损坏/
    # 不可读=unavailable，数值给 None，绝不伪装成 0/空。
    tasks, tasks_state = ro_rows_state(
        state_db,
        "SELECT task_id, source, substr(goal, 1, 200) AS goal,"
        " routed_agent, executor_agent,"
        " tool_id, status, verdict, substr(summary, 1, 600) AS summary,"
        " substr(output_preview, 1, 600) AS output_preview, audit_id,"
        " created_at FROM agent_tasks "
        "ORDER BY created_at DESC LIMIT 10")
    if tasks is None and tasks_state == "unavailable":
        # 旧库缺详情列时回退基础字段；仍失败才 unavailable。
        tasks, tasks_state = ro_rows_state(
            state_db,
            "SELECT task_id, source, substr(goal, 1, 200) AS goal,"
            " routed_agent, tool_id,"
            " status, verdict, created_at FROM agent_tasks "
            "ORDER BY created_at DESC LIMIT 10")
    goals, goals_state = ro_rows_state(
        state_db,
        "SELECT goal_id, substr(title, 1, 200) AS title, status,"
        " steps_used, max_steps,"
        " verdict, updated_at FROM agent_goals "
        "ORDER BY created_at DESC LIMIT 10")
    memory_rows, memory_state = ro_rows_state(
        data_dir / "agent_memory.sqlite3",
        "SELECT COUNT(*) AS n FROM agent_memories")
    recent_memory, _ = ro_rows_state(
        data_dir / "agent_memory.sqlite3",
        "SELECT substr(content, 1, 300) AS content, importance,"
        " created_at FROM agent_memories "
        "ORDER BY created_at DESC LIMIT 5")
    recent_memory = recent_memory or []
    health = _safe(lambda: collect_health(root, data_dir),
                   {"score": None, "status": "unknown",
                    "checks": [], "issues": []})
    alerts = _safe(lambda: collect_alerts(data_dir),
                   {"alerts": [], "unacknowledged": None,
                    "critical_unacknowledged": None,
                    "state": "unavailable"})
    evaluation = _safe(lambda: collect_evaluation(data_dir),
                       {"available": False,
                        "tasks": {"total": 0, "completed": 0,
                                  "success_rate": None}})
    queue = _safe(lambda: collect_queue(data_dir),
                  {"available": False, "counts": {}, "tasks": []})
    scheduler = _safe(
        lambda: collect_scheduler_health(data_dir),
        {"available": False, "status": "never",
         "last_tick_at": None, "next_expected_at": None,
         "age_seconds": None, "stale": False,
         "heartbeat_count": 0})
    approvals = _safe(lambda: pending_approvals(data_dir),
                      {"queue_exists": False, "pending": None,
                       "requests": []})
    # 首页运行状态：全部真实聚合。uninitialized（尚无记录）
    # 给 0 并标注状态；unavailable（不可读）给 None，
    # 页面显示「-」，绝不拿 0 冒充无数据。
    now_local = datetime.now().astimezone()
    today = now_local.date().isoformat()
    today_rows, today_state = ro_rows_state(
        state_db,
        "SELECT COUNT(*) AS n FROM agent_tasks "
        "WHERE status = 'completed' AND substr(created_at, 1, 10) = ?",
        (today,))
    goals_total_rows, goals_total_state = ro_rows_state(
        state_db, "SELECT COUNT(*) AS n FROM agent_goals")
    goals_running, goals_running_state = ro_rows_state(
        state_db,
        "SELECT COUNT(*) AS n FROM agent_goals "
        "WHERE status = 'running'")
    queue_counts = queue.get("counts") or {}
    queue_state = ("ok" if queue.get("available")
                   else "unavailable" if queue.get("error")
                   else "uninitialized")
    hour = now_local.hour
    greeting = ("早上好" if 5 <= hour < 12 else
                "下午好" if 12 <= hour < 18 else "晚上好")
    in_progress = None
    if queue_state != "unavailable" \
            and goals_running_state != "unavailable":
        in_progress = (
            int(queue_counts.get("queued") or 0)
            + int(queue_counts.get("running") or 0)
            + (goals_running[0]["n"] if goals_running else 0))
    home = {
        "greeting": f"{greeting}，兄弟！",
        "today_completed": (
            None if today_state == "unavailable"
            else today_rows[0]["n"] if today_rows else 0),
        "in_progress": in_progress,
        "success_rate": (evaluation.get("tasks") or {}).get(
            "success_rate"),
        "health_score": health.get("score"),
        "health_status": health.get("status"),
        "system_ok": health.get("status") == "healthy",
        # C-M1：不可读给 None 显示 -，不拿 ||0 冒充无告警。
        "unacknowledged_alerts": (
            None if alerts.get("state") == "unavailable"
            or alerts.get("error")
            else alerts.get("unacknowledged")),
        "critical_alerts": (
            None if alerts.get("state") == "unavailable"
            or alerts.get("error")
            else alerts.get("critical_unacknowledged")),
        "data_sources": {
            "tasks": tasks_state,
            "goals": goals_state,
            "memory": memory_state,
            "queue": queue_state,
            "health": "unavailable" if health.get("error")
                      else "ok",
            "alerts": ("unavailable"
                       if alerts.get("error")
                       or alerts.get("state") == "unavailable"
                       else alerts.get("state") or "ok"),
        },
    }
    # v1.1 晨间简报 + 快捷模板（只读聚合/只渲染不派发；
    # 复用已采集项避免重复采集与口径不一致）。
    briefing = _safe(
        lambda: build_morning_briefing(
            root, data_dir, now=now_local,
            precollected={"health": health, "alerts": alerts,
                          "queue": queue, "approvals": approvals,
                          "scheduler": scheduler}),
        {"greeting": home["greeting"], "suggestions": [],
         "data_sources": {}, "error": None})
    templates = _safe(lambda: list_templates(data_dir),
                      {"templates": [], "builtin_count": None,
                       "custom_count": None,
                       "custom_error": "模板库不可读",
                       "categories": []})
    return {
        "generated_at": datetime.now().astimezone().strftime(
            "%Y-%m-%d %H:%M:%S %Z"),
        # 当前模型来源（配置口径，不连接回环）：默认 Mock，
        # 显式 --enable-local 才标注本地模型。
        "model": _safe(
            lambda: local_model_status(
                transport_enabled=enable_local_model is True,
                model=local_model),
            {"provider": "mock_fallback", "model": local_model,
             "transport_enabled": False,
             "source_label": "Mock（本地模型状态不可用）",
             "identity_verified": False}),
        "home": home,
        "health": health,
        "alerts": alerts,
        "evaluation": evaluation,
        "queue": queue,
        "scheduler": scheduler,
        "briefing": briefing,
        "templates": templates,
        "rules": _safe(lambda: collect_rules(data_dir),
                       {"available": False, "rules": [],
                        "enabled_count": 0, "total": 0,
                        "executions": []}),
        "approvals": approvals,
        "skills": _safe(_skills, {"skills": [], "error": None}),
        "plugins": _safe(
            lambda: collect_plugins(root / "plugins",
                                    data_dir=data_dir),
            {"plugins": [], "enabled_count": 0, "error": None}),
        "tasks": tasks or [],
        "tasks_state": tasks_state,
        "goals": goals or [],
        "goals_state": goals_state,
        "goals_total": (None if goals_total_state == "unavailable"
                        else goals_total_rows[0]["n"]
                        if goals_total_rows else 0),
        "memory": {
            "count": (None if memory_state == "unavailable"
                      else memory_rows[0]["n"]
                      if memory_rows else 0),
            "state": memory_state,
            "recent": recent_memory},
        "trends": _safe(lambda: collect_trends(data_dir),
                        {"available": False, "points": [],
                         "count": 0, "latest": None}),
        "visualization": _safe(
            lambda: collect_visualization(data_dir),
            {"available": False, "days": 14, "daily_tasks": [],
             "success": None, "tool_distribution": None,
             "activity": None, "memory_growth": None,
             "home_sparkline": {"label": "", "dates": [],
                                "daily_completed": []}}),
        "topology": _safe(lambda: collect_topology(root),
                          {"available": False, "nodes": [],
                           "edges": [], "error": None}),
    }


# ------------------------------------------------------------------ 页面
_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>轩哥AI智能体平台</title>
<style>
:root{color-scheme:dark;--cyan:#00b7ff;--blue:#0a84ff;--violet:#8b5cff;
--green:#00d68f;--red:#ff4d6d;--amber:#ffb020;--ink:#eaf6ff;--dim:#8fa8c8;
--card:rgba(13,28,56,.78);--line:rgba(0,183,255,.25)}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;color:var(--ink);min-height:100vh;
font-family:"Segoe UI",system-ui,"Microsoft YaHei",sans-serif;
background:radial-gradient(700px 420px at 50% -8%,rgba(0,132,255,.35),transparent),
radial-gradient(500px 360px at 95% 18%,rgba(139,92,255,.22),transparent),
linear-gradient(180deg,#04102e 0,#030a1e 55%,#02061a 100%)}
main{max-width:480px;margin:0 auto;padding:16px 14px 104px}
@media(min-width:760px){main{max-width:560px}}
.view{display:none}.view.active{display:block;animation:fade .25s ease}
@keyframes fade{from{opacity:0;transform:translateY(6px)}to{opacity:1}}
.topbar{display:flex;align-items:center;gap:12px;padding:6px 2px 12px}
.xlogo{flex:0 0 auto;filter:drop-shadow(0 0 10px rgba(0,183,255,.8))}
.topbar h1{margin:0;font-size:21px;letter-spacing:.02em}
.topbar .slogan{color:var(--dim);font-size:12.5px;margin-top:2px}
.icon-btn{margin-left:auto;position:relative;width:42px;height:42px;
border-radius:50%;border:1px solid var(--line);background:rgba(10,24,52,.8);
color:var(--ink);font-size:19px;cursor:pointer;display:grid;place-items:center}
.icon-btn+.icon-btn{margin-left:8px}
.badge{position:absolute;top:-4px;right:-4px;min-width:18px;height:18px;
padding:0 5px;border-radius:9px;background:var(--red);color:#fff;
font-size:11px;font-weight:700;display:grid;place-items:center;
box-shadow:0 0 10px rgba(255,77,109,.8)}
.badge[hidden]{display:none}
.hero{display:flex;align-items:flex-end;gap:4px;margin:2px 0 14px;
border-radius:20px;padding:14px 12px 12px;position:relative;overflow:hidden;
background:radial-gradient(320px 200px at 22% 70%,rgba(0,183,255,.35),transparent),
linear-gradient(135deg,rgba(8,32,76,.9),rgba(5,14,40,.92));
border:1px solid var(--line);box-shadow:0 8px 32px rgba(0,90,255,.25)}
.robot{flex:0 0 38%;max-width:170px;filter:drop-shadow(0 6px 18px rgba(0,150,255,.55))}
.bubble{flex:1;background:rgba(10,34,80,.72);border:1px solid rgba(0,183,255,.45);
border-radius:16px;padding:14px 14px 12px;position:relative;margin-bottom:10px}
.bubble:before{content:"";position:absolute;left:-9px;bottom:34px;width:16px;
height:16px;background:inherit;border-left:1px solid rgba(0,183,255,.45);
border-bottom:1px solid rgba(0,183,255,.45);transform:rotate(45deg)}
.bubble .hi{font-size:21px;font-weight:700}
.bubble .ready{color:#c7e4ff;font-size:13.5px;margin:5px 0 12px}
.start-btn{display:flex;align-items:center;justify-content:center;gap:8px;
width:100%;border:0;border-radius:999px;padding:12px;cursor:pointer;
background:linear-gradient(90deg,#0a84ff,#00b7ff);color:#fff;
font-size:16px;font-weight:700;box-shadow:0 6px 20px rgba(0,132,255,.55)}
.start-btn:active{transform:scale(.98)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:14px}
.tile{display:flex;align-items:center;gap:12px;text-align:left;cursor:pointer;
background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:16px 14px;color:var(--ink);width:100%}
.tile:active{transform:scale(.98)}
.tile .ic{flex:0 0 auto;width:46px;height:46px;border-radius:13px;
display:grid;place-items:center}
.tile .t{font-size:16.5px;font-weight:700}
.tile .d{color:var(--dim);font-size:12px;margin-top:3px}
.tile .chev{margin-left:auto;color:var(--dim);font-size:20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:15px 16px;margin:12px 0;backdrop-filter:blur(6px)}
.card h2{margin:0 0 10px;font-size:16px;display:flex;align-items:center;gap:8px}
.card h2 .more{margin-left:auto;color:var(--dim);font-size:12.5px;
background:none;border:0;cursor:pointer}
.sys-ok{margin-left:auto;font-size:12.5px;color:var(--green);
background:rgba(0,214,143,.14);border-radius:999px;padding:4px 10px}
.sys-bad{color:var(--amber);background:rgba(255,176,32,.14)}
.stats{display:grid;grid-template-columns:repeat(4,1fr);text-align:center}
.stat+.stat{border-left:1px solid rgba(143,168,200,.22)}
.stat .v{font-size:23px;font-weight:800}
.stat .k{color:var(--dim);font-size:11.5px;margin-top:3px}
.home-spark{margin-top:12px;border-top:1px solid rgba(143,168,200,.16);
padding-top:8px}
.home-spark .k{color:var(--dim);font-size:11.5px}
.home-spark svg{width:100%;height:44px;display:block}
.viz-donut{display:flex;align-items:center;gap:16px;flex-wrap:wrap}
.viz-legend{font-size:13px;color:var(--dim);line-height:1.9}
.card h3{font-size:13.5px;color:var(--cyan);margin:16px 0 4px}
.task-row{display:flex;align-items:center;gap:10px;padding:9px 0;
border-top:1px solid rgba(143,168,200,.16);font-size:14px}
.task-row:first-of-type{border-top:0}
.task-row .when{margin-left:auto;color:var(--dim);font-size:12px;white-space:nowrap}
.tag{flex:0 0 auto;font-size:11.5px;border-radius:999px;padding:3px 9px}
.tag.done{background:rgba(0,214,143,.18);color:var(--green)}
.tag.run{background:rgba(0,183,255,.18);color:var(--cyan)}
.tag.fail{background:rgba(255,77,109,.18);color:var(--red)}
.tag.wait{background:rgba(255,176,32,.18);color:var(--amber)}
.bottom-nav{position:fixed;left:50%;transform:translateX(-50%);bottom:0;
width:min(480px,100%);display:grid;grid-template-columns:repeat(5,1fr);
background:rgba(4,12,34,.94);border-top:1px solid var(--line);
padding:8px 4px calc(8px + env(safe-area-inset-bottom));z-index:20;
backdrop-filter:blur(10px)}
@media(min-width:760px){.bottom-nav{width:560px}}
.nav-btn{background:none;border:0;color:var(--dim);cursor:pointer;
font-size:11.5px;display:flex;flex-direction:column;align-items:center;
gap:3px;position:relative;padding:2px 0}
.nav-btn svg{width:24px;height:24px}
.nav-btn.active{color:var(--cyan)}
.nav-btn .badge{top:-2px;right:calc(50% - 24px)}
.nav-plus{width:52px;height:52px;border-radius:50%;margin-top:-26px;
background:linear-gradient(180deg,#19c2ff,#0a84ff);color:#fff;font-size:30px;
display:grid;place-items:center;box-shadow:0 6px 22px rgba(0,150,255,.65);
border:2px solid rgba(160,225,255,.8)}
.kpis{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}
.kpi{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:13px}
.kpi .k{color:var(--dim);font-size:11.5px;letter-spacing:.1em}
.kpi .v{font-size:25px;font-weight:800;color:var(--cyan)}
table{width:100%;border-collapse:collapse;font-size:12.5px}
td,th{padding:6px 6px;border-bottom:1px solid rgba(143,168,200,.18);
text-align:left;vertical-align:top;word-break:break-word}
.ok{color:var(--green)} .bad{color:var(--red)} .warn{color:var(--amber)}
.dim{color:var(--dim);font-size:12.5px}
button.act{background:rgba(0,183,255,.14);color:var(--ink);
border:1px solid rgba(0,183,255,.5);border-radius:8px;padding:6px 13px;
cursor:pointer;font-size:13px}
button.danger{border-color:rgba(255,77,109,.6);background:rgba(255,77,109,.12)}
textarea{width:100%;min-height:84px;background:rgba(3,10,28,.85);
color:var(--ink);border:1px solid rgba(0,183,255,.45);border-radius:13px;
padding:12px;font-size:15px}
pre{white-space:pre-wrap;word-break:break-word;background:rgba(3,10,28,.85);
border:1px solid rgba(143,168,200,.3);border-radius:12px;padding:11px;
font-size:13px;max-height:460px;overflow:auto}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:10px}
svg.chart{width:100%;height:auto;display:block;margin-top:8px;
background:rgba(2,8,24,.55);border:1px solid rgba(0,183,255,.18);
border-radius:12px}
.gridline{stroke:rgba(0,183,255,.14)}
.svg-label{fill:var(--dim);font-size:11px;font-family:Consolas,monospace}
.topo-name{fill:#fff;font-size:13px;font-weight:600}
.topo-edge{stroke-dasharray:5 5;animation:dashflow 1.6s linear infinite}
@keyframes dashflow{to{stroke-dashoffset:-20}}
.halo{animation:halo 2.4s ease-in-out infinite;transform-origin:center;
transform-box:fill-box}
@keyframes halo{0%,100%{opacity:.25}50%{opacity:.8}}
.trend-line{stroke-dasharray:1400;stroke-dashoffset:1400;
animation:drawline 1.8s ease-out forwards}
@keyframes drawline{to{stroke-dashoffset:0}}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;
background:var(--green);box-shadow:0 0 10px var(--green);
animation:pulse 1.8s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.view-title{font-size:20px;font-weight:800;margin:8px 2px 4px}
footer{color:var(--dim);font-size:12px;text-align:center;margin-top:16px}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 12px}
.chip{border:1px solid rgba(0,183,255,.5);background:rgba(0,183,255,.12);
color:var(--ink);border-radius:999px;padding:8px 16px;font-size:14px;cursor:pointer}
.chip:active{transform:scale(.97)}
.chat-card{border:1px solid var(--line);border-radius:14px;padding:12px 14px;
margin-top:12px;background:rgba(3,10,28,.55)}
.chat-card .q{font-weight:700;margin-bottom:6px}
.chat-card .meta{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.chat-card pre{margin:8px 0 0;max-height:320px}
.typing-caret{display:inline-block;width:8px;height:15px;background:var(--cyan);
vertical-align:-2px;animation:pulse .8s steps(1) infinite}
.wb-tools{display:flex;gap:8px;margin:10px 0;flex-wrap:wrap}
.wb-tools input{flex:1;min-width:160px;background:rgba(3,10,28,.85);
color:var(--ink);border:1px solid rgba(0,183,255,.45);border-radius:999px;
padding:10px 16px;font-size:14px}
.card h2 .fold{margin-left:auto;background:none;border:0;color:var(--dim);
font-size:15px;cursor:pointer;padding:2px 6px}
.card.folded>*:not(h2){display:none}
.card.hidden-by-search{display:none}
.alert-flow{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;align-items:center}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:999px;overflow:hidden}
.seg button{background:none;border:0;color:var(--dim);padding:8px 16px;
font-size:14px;cursor:pointer}
.seg button.active{background:rgba(0,183,255,.25);color:var(--ink);font-weight:700}
.set-row{display:flex;align-items:center;gap:10px;padding:10px 0;
border-top:1px solid rgba(143,168,200,.16);font-size:14.5px}
.set-row:first-of-type{border-top:0}
.set-row .grow{flex:1}
html[data-theme="light"]{color-scheme:light;--ink:#0a2547;--dim:#4d6a8f;
--card:rgba(255,255,255,.88);--line:rgba(10,110,200,.3)}
html[data-theme="light"] body{background:radial-gradient(700px 420px at 50% -8%,rgba(0,150,255,.22),transparent),linear-gradient(180deg,#eaf5ff,#dbeeff 60%,#cfe6ff)}
html[data-theme="light"] textarea,html[data-theme="light"] pre,
html[data-theme="light"] .wb-tools input{background:rgba(255,255,255,.92)}
html[data-theme="light"] .bottom-nav{background:rgba(240,249,255,.95)}
html[data-theme="light"] .chat-card{background:rgba(255,255,255,.75)}
html[data-theme="light"] svg.chart{background:rgba(255,255,255,.65)}
html[data-font="large"] body{font-size:17px}
html[data-font="large"] .card h2{font-size:18px}
html[data-font="large"] table{font-size:14.5px}
.task-row.tappable{cursor:pointer;border-radius:10px;padding-left:6px;
padding-right:6px;margin:0 -6px}
.task-row.tappable:active{background:rgba(0,183,255,.14)}
.task-row .chev{color:var(--dim);font-size:18px;flex:0 0 auto}
.approval{border:1px solid var(--line);border-radius:14px;padding:12px 14px;
margin:10px 0;background:rgba(3,10,28,.5)}
.approval .head{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.approval .path{font-weight:700;word-break:break-all}
.approval pre.diff{margin:10px 0;max-height:300px}
.sheet-mask{position:fixed;inset:0;background:rgba(1,4,16,.66);
z-index:40;display:none}
.sheet-mask.open{display:block}
.sheet{position:fixed;left:50%;transform:translate(-50%,105%);bottom:0;
width:min(480px,100%);max-height:86vh;overflow:auto;z-index:41;
background:linear-gradient(180deg,#0a1f4d,#04102e);
border:1px solid rgba(0,183,255,.5);border-bottom:0;
border-radius:22px 22px 0 0;padding:10px 18px calc(20px + env(safe-area-inset-bottom));
box-shadow:0 -12px 44px rgba(0,120,255,.4);transition:transform .28s ease}
@media(min-width:760px){.sheet{width:560px}}
.sheet.open{transform:translate(-50%,0)}
.sheet .grab{width:44px;height:5px;border-radius:3px;margin:4px auto 12px;
background:rgba(143,168,200,.55)}
.sheet h2{margin:0 0 4px;font-size:18px;word-break:break-word}
.sheet .close-x{float:right;width:36px;height:36px;border-radius:50%;
border:1px solid var(--line);background:rgba(10,24,52,.85);
color:var(--ink);font-size:16px;cursor:pointer}
.kv{display:grid;grid-template-columns:92px 1fr;gap:7px 12px;margin:14px 0;
font-size:14px}
.kv .k{color:var(--dim)}
.kv .v{word-break:break-word}
.sheet pre{max-height:260px}
.sheet .actions{display:flex;gap:10px;margin-top:14px}
.sheet .actions button{flex:1;padding:13px;font-size:15px;border-radius:12px}
html[data-theme="light"] .sheet{background:linear-gradient(180deg,#ffffff,#e3f1ff)}
html[data-theme="light"] .approval{background:rgba(255,255,255,.75)}
.skel{border-radius:10px;min-height:16px;margin:8px 0;
background:linear-gradient(100deg,rgba(0,183,255,.10) 40%,
rgba(0,183,255,.28) 50%,rgba(0,183,255,.10) 60%);
background-size:200% 100%;animation:shimmer 1.3s linear infinite}
.skel.tall{min-height:64px}.skel.mid{min-height:34px}
@keyframes shimmer{to{background-position:-200% 0}}
.live-dot{display:inline-block;width:8px;height:8px;border-radius:50%;
background:var(--green);box-shadow:0 0 8px var(--green);margin-right:5px}
.live-dot.paused{background:var(--amber);box-shadow:0 0 8px var(--amber)}
.quick-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;
margin:0 0 14px}
.quick{display:flex;flex-direction:column;align-items:center;gap:6px;
background:var(--card);border:1px solid var(--line);border-radius:16px;
padding:13px 4px 11px;color:var(--ink);cursor:pointer;font-size:13px}
.quick:active{transform:scale(.96)}
.quick .qi{font-size:22px;line-height:1}
@media(prefers-reduced-motion:reduce){*{animation:none!important}
.sheet{transition:none}}
</style></head><body><main>

<!-- 首页 -->
<section class="view active" id="view-home">
<div class="topbar">
<svg class="xlogo" width="46" height="40" viewBox="0 0 46 40" aria-hidden="true">
<defs><linearGradient id="xg" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#19c2ff"/><stop offset="1" stop-color="#0a5cff"/>
</linearGradient></defs>
<path d="M4 3 L20 17 L12 37 L2 37 L11 20 L3 3 Z" fill="url(#xg)"/>
<path d="M42 3 L26 17 L34 37 L44 37 L35 20 L43 3 Z" fill="url(#xg)" opacity=".85"/>
</svg>
<div><h1>轩哥AI智能体平台</h1>
<div class="slogan">让AI为你工作，创造更大价值</div></div>
<button class="icon-btn" type="button" data-goto="messages" aria-label="消息">🔔
<span class="badge" id="bell-badge" hidden></span></button>
<button class="icon-btn" type="button" data-goto="mine" aria-label="设置">⚙️</button>
</div>

<div class="hero">
<svg class="robot" viewBox="0 0 170 190" role="img" aria-label="轩哥AI机器人吉祥物">
<defs><linearGradient id="body" x1="0" y1="0" x2="0" y2="1">
<stop offset="0" stop-color="#f4fbff"/><stop offset="1" stop-color="#9fd4ff"/>
</linearGradient>
<radialGradient id="visor" cx=".5" cy=".4" r=".8">
<stop offset="0" stop-color="#123a7a"/><stop offset="1" stop-color="#020b26"/>
</radialGradient></defs>
<ellipse cx="85" cy="176" rx="62" ry="10" fill="rgba(0,150,255,.35)"/>
<path d="M38 128 Q85 108 132 128 L126 172 Q85 184 44 172 Z" fill="url(#body)"/>
<path d="M72 138 L84 150 L76 164 L68 164 L76 151 L68 138 Z" fill="#0a84ff"/>
<path d="M98 138 L86 150 L94 164 L102 164 L94 151 L102 138 Z" fill="#0a84ff" opacity=".85"/>
<path d="M40 132 Q14 124 18 100" stroke="url(#body)" stroke-width="15"
fill="none" stroke-linecap="round"/>
<circle cx="19" cy="94" r="12" fill="url(#body)"/>
<rect x="13" y="70" width="11" height="20" rx="5.5" fill="url(#body)"/>
<rect x="26" y="18" width="118" height="92" rx="42" fill="url(#body)"/>
<rect x="38" y="30" width="94" height="68" rx="32" fill="url(#visor)"/>
<path d="M56 66 Q66 52 76 66" stroke="#19e3ff" stroke-width="6" fill="none"
stroke-linecap="round"/>
<path d="M94 66 Q104 52 114 66" stroke="#19e3ff" stroke-width="6" fill="none"
stroke-linecap="round"/>
<path d="M74 82 Q85 90 96 82" stroke="#19e3ff" stroke-width="4" fill="none"
stroke-linecap="round"/>
<circle cx="24" cy="64" r="13" fill="#0a84ff"/>
<circle cx="24" cy="64" r="6" fill="#19e3ff"/>
<circle cx="146" cy="64" r="13" fill="#0a84ff"/>
<circle cx="146" cy="64" r="6" fill="#19e3ff"/>
<path d="M52 22 Q85 4 118 22" stroke="#19c2ff" stroke-width="5" fill="none"
stroke-linecap="round" opacity=".8"/>
</svg>
<div class="bubble">
<div class="hi" id="greeting">你好，兄弟！</div>
<div class="ready">我已准备就绪，随时为你服务 🚀</div>
<button class="start-btn" type="button" id="start-task">▶ 开始任务</button>
</div></div>

<div class="grid2">
<button class="tile" type="button" data-goto="publish">
<span class="ic" style="background:rgba(0,183,255,.2)">
<svg width="28" height="28" viewBox="0 0 24 24"><path d="M4 3h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H9l-5 4V5a2 2 0 0 1 2-2z" fill="#19c2ff"/><circle cx="8" cy="10" r="1.4" fill="#04224d"/><circle cx="12.5" cy="10" r="1.4" fill="#04224d"/><circle cx="17" cy="10" r="1.4" fill="#04224d"/></svg></span>
<span><span class="t">智能对话</span><div class="d">与轩哥AI自由交流</div></span>
<span class="chev">›</span></button>
<button class="tile" type="button" data-goto="workbench" data-anchor="sec-queue">
<span class="ic" style="background:rgba(0,214,143,.18)">
<svg width="28" height="28" viewBox="0 0 24 24"><rect x="5" y="3" width="14" height="18" rx="2" fill="#00d68f"/><path d="M8.5 12l2 2 3.5-4M8.5 17l2 2 3.5-4" stroke="#04331f" stroke-width="1.8" fill="none" stroke-linecap="round"/></svg></span>
<span><span class="t">任务管理</span><div class="d">查看与管理任务</div></span>
<span class="chev">›</span></button>
<button class="tile" type="button" data-goto="workbench" data-anchor="sec-topology">
<span class="ic" style="background:rgba(139,92,255,.2)">
<svg width="28" height="28" viewBox="0 0 24 24"><circle cx="12" cy="8" r="3.4" fill="#a884ff"/><circle cx="5" cy="10" r="2.6" fill="#8b5cff"/><circle cx="19" cy="10" r="2.6" fill="#8b5cff"/><path d="M5 20c0-3.4 3.1-5 7-5s7 1.6 7 5z" fill="#a884ff"/></svg></span>
<span><span class="t">智能体团队</span><div class="d">多智能体协同工作</div></span>
<span class="chev">›</span></button>
<button class="tile" type="button" data-goto="workbench" data-anchor="sec-rules">
<span class="ic" style="background:rgba(255,176,32,.16)">
<svg width="28" height="28" viewBox="0 0 24 24"><path d="M13 2L4 14h6l-1 8 9-12h-6z" fill="#ffb020"/></svg></span>
<span><span class="t">自动化控制</span><div class="d">管理工作流与工具</div></span>
<span class="chev">›</span></button>
</div>

<div class="quick-grid" aria-label="常用任务一键入口">
<button class="quick" type="button" data-quick="项目巡检">
<span class="qi">🔍</span>巡检</button>
<button class="quick" type="button" data-quick="/health">
<span class="qi">💚</span>健康</button>
<button class="quick" type="button" data-quick="生成周报">
<span class="qi">📋</span>周报</button>
<button class="quick" type="button" data-quick="/status">
<span class="qi">📊</span>状态</button>
<button class="quick" type="button" data-quick="查看项目结构">
<span class="qi">🗂</span>结构</button>
<button class="quick" type="button" data-quick="查看系统信息">
<span class="qi">🖥</span>系统</button>
<button class="quick" type="button" data-goto="messages">
<span class="qi">✅</span>审批</button>
<button class="quick" type="button" data-goto="workbench" data-anchor="sec-charts">
<span class="qi">📈</span>图表</button>
</div>

<section class="card"><h2>💚 运行状态
<span class="sys-ok" id="sys-state">● 加载中</span></h2>
<div class="stats">
<div class="stat"><div class="v" id="st-today">-</div><div class="k">今日完成任务</div></div>
<div class="stat"><div class="v" id="st-running">-</div><div class="k">进行中任务</div></div>
<div class="stat"><div class="v" id="st-rate">-</div><div class="k">成功率</div></div>
<div class="stat"><div class="v" id="st-health">-</div><div class="k">健康分</div></div>
</div>
<div class="home-spark"><div class="k" id="home-spark-label">近 14 天每日完成</div>
<div id="home-sparkline"><div class="skel tall"></div></div></div></section>

<section class="card"><h2>☀️ 晨间简报
<button class="more" type="button" data-goto="publish">快捷模板 ›</button></h2>
<div id="briefing" aria-busy="true"><div class="skel mid"></div></div></section>

<section class="card"><h2>🗂 最近任务
<button class="more" type="button" data-goto="workbench"
data-anchor="sec-tasks">查看全部 ›</button></h2>
<div id="recent-tasks" aria-busy="true"><div class="skel mid"></div><div class="skel mid"></div><div class="skel mid"></div></div></section>
</section>

<!-- 工作台 -->
<section class="view" id="view-workbench">
<div class="view-title">工作台</div>
<p class="dim">本地控制台 · 仅 127.0.0.1 · token 鉴权 · 手动运行
（非生产 Listener/SCM）· <span id="generated">加载中…</span><br>
<span class="live-dot" id="live-dot"></span><span id="live-state">实时刷新中（30 秒）</span>
<button class="act" id="refresh" type="button">刷新</button></p>
<div class="wb-tools"><input id="wb-search" type="search"
placeholder="🔍 搜索工作台区块（标题/内容）" aria-label="搜索工作台区块">
<button class="act" id="wb-expand" type="button">全部展开</button>
<button class="act" id="wb-collapse" type="button">全部折叠</button></div>
<p class="dim" id="wb-search-note" hidden></p>
<section class="kpis" id="kpis"></section>
<section class="card"><h2><span class="dot"></span> 指标趋势 TRENDS</h2>
<div id="trends"></div></section>
<section class="card" id="sec-charts"><h2>数据图表 CHARTS</h2>
<div id="charts" aria-busy="true"><div class="skel tall"></div><div class="skel tall"></div></div></section>
<section class="card" id="sec-topology"><h2>智能体拓扑 TOPOLOGY</h2>
<div id="topology"></div></section>
<section class="card"><h2>健康检查 HEALTH</h2><div id="health"></div></section>
<section class="card" id="sec-queue"><h2>任务队列 QUEUE</h2>
<div id="queue"></div></section>
<section class="card" id="sec-scheduler"><h2>调度健康 SCHEDULER</h2>
<div id="scheduler"></div></section>
<section class="card" id="sec-rules"><h2>自动化规则 RULES</h2>
<div id="rules"></div></section>
<section class="card" id="sec-tasks"><h2>最近任务 TASKS</h2>
<div id="tasks"></div></section>
<section class="card"><h2>自主目标 GOALS</h2><div id="goals"></div></section>
<section class="card"><h2>长期记忆 MEMORY</h2><div id="memory"></div></section>
<section class="card"><h2>技能 SKILLS</h2><div id="skills"></div></section>
<section class="card"><h2>插件 PLUGINS</h2><div id="plugins"></div></section>
</section>

<!-- 发布任务 / 对话 -->
<section class="view" id="view-publish">
<div class="view-title">智能对话</div>
<section class="card"><h2>对话 COMMAND</h2>
<div class="chips" aria-label="快捷指令">
<button class="chip" type="button" data-quick="项目巡检">🔍 巡检</button>
<button class="chip" type="button" data-quick="/health">💚 健康</button>
<button class="chip" type="button" data-quick="生成周报">📋 周报</button>
<button class="chip" type="button" data-quick="/status">📊 状态</button>
</div>
<textarea id="chat-text" placeholder="例如：查看项目结构 / 生成报告 / 查看系统信息（写操作仍走审批门）"></textarea>
<div class="row"><button class="start-btn" style="width:auto;padding:11px 30px"
id="chat-send" type="button">发送</button>
<span class="dim" id="chat-state"></span></div>
<div id="chat-cards" aria-live="polite"></div></section>
<section class="card"><h2>⚡ 快捷任务模板</h2>
<p class="dim">一键参数化填入对话框（默认值已填，必填参数留
{name} 待改）；只填入不自动发送，发送后仍走安全门，
写意图/报告走审批门。自定义模板用 tools\\daily.py
template-add 添加。</p>
<div id="template-list"><div class="skel mid"></div></div></section>
</section>

<!-- 消息 -->
<section class="view" id="view-messages">
<div class="view-title">消息</div>
<section class="card"><h2>告警 ALERTS</h2>
<div class="alert-flow"><span class="dim" id="alert-summary">加载中…</span>
<button class="act" id="ack-all" type="button">全部确认</button>
<button class="act" id="ack-critical" type="button">仅确认 critical</button></div>
<div id="alerts" aria-busy="true"><div class="skel mid"></div></div></section>
<section class="card"><h2>待审批 APPROVALS</h2><div id="approvals" aria-busy="true"><div class="skel tall"></div></div></section>
</section>

<!-- 我的 -->
<section class="view" id="view-mine">
<div class="view-title">我的</div>
<section class="card"><h2>平台状态</h2><div id="mine-status"></div></section>
<section class="card"><h2>外观设置</h2>
<div class="set-row"><span class="grow">主题</span>
<span class="seg" id="theme-seg">
<button type="button" data-theme="dark">🌙 深色</button>
<button type="button" data-theme="light">☀️ 浅色</button></span></div>
<div class="set-row"><span class="grow">字体大小</span>
<span class="seg" id="font-seg">
<button type="button" data-font="normal">标准</button>
<button type="button" data-font="large">大字</button></span></div>
<p class="dim">偏好只存本机浏览器（localStorage），不上传、不影响安全门。</p>
</section>
<section class="card"><h2>安全边界</h2>
<p class="dim">默认零成本离线运行：不发真实模型请求、不启动生产
Listener/SCM、不接真实交易。控制台仅绑定 127.0.0.1 并须 token 鉴权；
写文件走审批门，批准仅作决定、执行仍由智能体工具一次性完成；
全部为模拟/纸面状态，非实盘，不构成投资建议。关闭运行窗口即停止服务。</p>
</section>
</section>

<footer>轩哥AI智能体平台 v__XG_VERSION__ · 本地控制台 · 关闭运行窗口即停止服务</footer>
</main>

<div class="sheet-mask" id="sheet-mask"></div>
<div class="sheet" id="detail-sheet" role="dialog" aria-modal="true"
aria-label="详情" hidden>
<div class="grab"></div>
<button class="close-x" type="button" id="sheet-close" aria-label="关闭详情">✕</button>
<div id="sheet-body"></div>
</div>

<nav class="bottom-nav" aria-label="底部导航">
<button class="nav-btn active" type="button" data-goto="home">
<svg viewBox="0 0 24 24"><path d="M12 3l9 8h-3v9h-4v-6H10v6H6v-9H3z" fill="currentColor"/></svg>首页</button>
<button class="nav-btn" type="button" data-goto="workbench">
<svg viewBox="0 0 24 24"><path d="M4 20V10h3v10zm6.5 0V4h3v16zm6.5 0v-7h3v7z" fill="currentColor"/></svg>工作台</button>
<button class="nav-btn" type="button" data-goto="publish" aria-label="发布任务">
<span class="nav-plus">+</span>发布任务</button>
<button class="nav-btn" type="button" data-goto="messages">
<svg viewBox="0 0 24 24"><path d="M12 22a2.4 2.4 0 0 0 2.4-2.4H9.6A2.4 2.4 0 0 0 12 22zm7-6v-1l-2-2v-5a5 5 0 0 0-4-4.9V2.5a1 1 0 0 0-2 0v.6a5 5 0 0 0-4 4.9v5l-2 2v1z" fill="currentColor"/></svg>
<span class="badge" id="nav-badge" hidden></span>消息</button>
<button class="nav-btn" type="button" data-goto="mine">
<svg viewBox="0 0 24 24"><circle cx="12" cy="8" r="4" fill="currentColor"/><path d="M4 21c0-4 3.6-6 8-6s8 2 8 6z" fill="currentColor"/></svg>我的</button>
</nav>

<script>
(function(){
var params=new URLSearchParams(location.search);
var token=params.get('token')||sessionStorage.getItem('xg-console-token')||'';
if(params.get('token')){sessionStorage.setItem('xg-console-token',token);
history.replaceState(null,'',location.pathname);}
try{var savedTheme=localStorage.getItem('xg-console-theme');
if(savedTheme==='light'||savedTheme==='dark')
document.documentElement.setAttribute('data-theme',savedTheme);
var savedFont=localStorage.getItem('xg-console-font');
if(savedFont==='large'||savedFont==='normal')
document.documentElement.setAttribute('data-font',savedFont);}catch(e){}
function markSeg(id,attr,value){
document.querySelectorAll('#'+id+' button').forEach(function(b){
b.classList.toggle('active',b.getAttribute(attr)===value);});}
function syncAppearance(){
markSeg('theme-seg','data-theme',
document.documentElement.getAttribute('data-theme')||'dark');
markSeg('font-seg','data-font',
document.documentElement.getAttribute('data-font')||'normal');}
document.body.addEventListener('click',function(ev){
var tb=ev.target.closest('#theme-seg button');
var fb=ev.target.closest('#font-seg button');
try{
if(tb){var t=tb.getAttribute('data-theme');
document.documentElement.setAttribute('data-theme',t);
localStorage.setItem('xg-console-theme',t);syncAppearance();}
if(fb){var f=fb.getAttribute('data-font');
document.documentElement.setAttribute('data-font',f);
localStorage.setItem('xg-console-font',f);syncAppearance();}
}catch(e){}});
function esc(v){return String(v==null?'':v)
.replace(/[\\u0000-\\u001f\\u007f-\\u009f\\u061c\\u200e\\u200f\\u202a-\\u202e\\u2066-\\u2069\\ufeff]/g,' ')
.replace(/[&<>"']/g,function(c){
return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function api(path,options){
options=options||{};options.headers=Object.assign(
{'X-XG-Token':token,'X-XG-Console':'1'},options.headers||{});
if(options.body){options.headers['Content-Type']='application/json';
options.body=JSON.stringify(options.body);}
return fetch(path,options).then(function(r){
return r.json().then(function(data){
if(!r.ok)throw new Error(data.error||('HTTP '+r.status));return data;});});}
function table(headers,rows){
if(!rows.length)return '<p class="dim">暂无数据</p>';
return '<table><tr>'+headers.map(function(h){
return '<th>'+esc(h)+'</th>';}).join('')+'</tr>'+rows.join('')+'</table>';}
function num(v){var n=Number(v);return isFinite(n)?n:null;}
function showView(name,anchor){
document.querySelectorAll('.view').forEach(function(v){
v.classList.toggle('active',v.id==='view-'+name);});
document.querySelectorAll('.nav-btn').forEach(function(b){
b.classList.toggle('active',b.getAttribute('data-goto')===name);});
window.scrollTo(0,0);
if(anchor){var el=document.getElementById(anchor);
if(el)setTimeout(function(){el.scrollIntoView({behavior:'smooth'});},60);}
if(name==='publish')setTimeout(function(){
document.getElementById('chat-text').focus();},80);}
document.body.addEventListener('click',function(ev){
var go=ev.target.closest('[data-goto]');
if(go)showView(go.getAttribute('data-goto'),
go.getAttribute('data-anchor'));});
document.getElementById('start-task').addEventListener('click',
function(){showView('publish');});

function cnt(v){var n=num(v);return n==null?0:Math.max(0,Math.floor(n));}
function sparkSvg(values){
var vals=(values||[]).map(cnt);
if(vals.length<2)return '<p class="dim">暂无任务记录，趋势待积累。</p>';
var W=720,H=88,pad=6,peak=Math.max.apply(null,vals.concat([1]));
var coords=vals.map(function(v,i){
return [pad+(W-2*pad)*i/(vals.length-1),
8+(peak-v)/peak*(H-24)];});
var pts=coords.map(function(c){
return c[0].toFixed(1)+','+c[1].toFixed(1);}).join(' ');
var last=coords[coords.length-1];
return '<svg viewBox="0 0 '+W+' '+H+'" role="img" '+
'aria-label="每日完成迷你趋势">'+
'<polygon points="'+pad+','+(H-8)+' '+pts+' '+(W-pad)+','+(H-8)+
'" fill="#00d68f" fill-opacity=".16"/>'+
'<polyline fill="none" stroke="#00d68f" stroke-opacity=".3" '+
'stroke-width="6" points="'+pts+'"/>'+
'<polyline fill="none" stroke="#00d68f" stroke-width="2.4" points="'+
pts+'"/><circle cx="'+last[0]+'" cy="'+last[1]+'" r="4" fill="#00d68f">'+
'<title>今日完成 '+vals[vals.length-1]+'</title></circle></svg>';}
function dailyBarSvg(daily){
if(!daily.length)return '<p class="dim">暂无任务记录。</p>';
var W=720,H=200,pad=34,bottom=30,top=16;
var peak=Math.max.apply(null,daily.map(function(d){
return cnt(d.total);}).concat([1]));
var slot=(W-pad-14)/daily.length,barW=Math.max(4,slot*.62),out='';
for(var i=0;i<5;i++){var y=top+i*(H-top-bottom)/4;
out+='<line x1="'+pad+'" x2="'+(W-14)+'" y1="'+y+'" y2="'+y+
'" class="gridline"/><text x="4" y="'+(y+4)+'" class="svg-label">'+
Math.round(peak*(4-i)/4)+'</text>';}
daily.forEach(function(d,i){
var done=cnt(d.completed),other=Math.max(0,cnt(d.total)-done);
var x=pad+i*slot+(slot-barW)/2,base=H-bottom;
var scale=(H-top-bottom)/peak,dh=done*scale,oh=other*scale;
var date=esc(String(d.date||'').slice(5));
out+='<rect x="'+x+'" y="'+(base-dh)+'" width="'+barW+'" height="'+dh+
'" fill="#00d68f" fill-opacity=".85"><title>'+date+' 完成 '+done+
'</title></rect>';
if(oh>0)out+='<rect x="'+x+'" y="'+(base-dh-oh)+'" width="'+barW+
'" height="'+oh+'" fill="#ffb020" fill-opacity=".85"><title>'+date+
' 其他 '+other+'</title></rect>';
if(i%2===0||i===daily.length-1)
out+='<text x="'+(x+barW/2)+'" y="'+(H-12)+
'" text-anchor="middle" class="svg-label">'+date+'</text>';});
out+='<text x="'+pad+'" y="'+(H-1)+'" class="svg-label" fill="#00d68f">'+
'■ 已完成</text><text x="'+(pad+76)+'" y="'+(H-1)+
'" class="svg-label" fill="#ffb020">■ 其他状态</text>';
return '<svg class="chart" viewBox="0 0 '+W+' '+H+'" role="img" '+
'aria-label="按日完成量柱状图">'+out+'</svg>';}
function successDonutSvg(success){
var rate=success?num(success.rate):null;
if(rate==null)return '<p class="dim">暂无任务记录，成功率待积累。</p>';
rate=Math.min(1,Math.max(0,rate));
var size=170,r=66,circ=2*Math.PI*r,c=size/2;
return '<div class="viz-donut"><svg width="'+size+'" height="'+size+
'" viewBox="0 0 '+size+' '+size+'" role="img" aria-label="成功率环形图">'+
'<circle cx="'+c+'" cy="'+c+'" r="'+r+'" fill="none" '+
'stroke="rgba(255,176,32,.28)" stroke-width="18"/>'+
'<circle cx="'+c+'" cy="'+c+'" r="'+r+'" fill="none" stroke="#00d68f" '+
'stroke-width="18" stroke-linecap="round" stroke-dasharray="'+
(circ*rate).toFixed(1)+' '+circ.toFixed(1)+
'" transform="rotate(-90 '+c+' '+c+')"/>'+
'<text x="'+c+'" y="'+(c+2)+'" text-anchor="middle" fill="#fff" '+
'font-size="30" font-weight="700">'+Math.round(rate*100)+'%</text>'+
'<text x="'+c+'" y="'+(c+24)+'" text-anchor="middle" '+
'class="svg-label">成功率</text></svg>'+
'<div class="viz-legend">■ <span class="ok">已完成 '+
cnt(success.completed)+'</span><br>■ <span class="bad">失败 '+
cnt(success.failed)+'</span><br>■ 其他 '+cnt(success.other)+
'<br>共 '+cnt(success.total)+' 个任务（全部历史）</div></div>';}
function toolBarsSvg(dist){
var tools=(dist&&dist.tools)||[];
if(!tools.length)return '<p class="dim">暂无工具调用记录。</p>';
var W=720,rowH=26,labelW=210,H=rowH*tools.length+8;
var peak=Math.max.apply(null,tools.map(function(t){
return cnt(t.count);}).concat([1]));
var colors=['#00b7ff','#8b5cff','#00d68f','#ffb020','#ff4d6d',
'#4da3ff','#c792ff','#7df3ff','#8fa8c8'],out='';
tools.forEach(function(t,i){
var count=cnt(t.count),share=num(t.share)||0,y=6+i*rowH;
var bw=(W-labelW-110)*count/peak;
out+='<text x="4" y="'+(y+14)+'" class="svg-label">'+
esc(String(t.tool_id||'').slice(0,30))+'</text>'+
'<rect x="'+labelW+'" y="'+(y+3)+'" width="'+Math.max(2,bw)+
'" height="13" rx="3" fill="'+colors[i%colors.length]+
'" fill-opacity=".85"><title>'+esc(t.tool_id)+' '+count+
' 次</title></rect><text x="'+(labelW+bw+8)+'" y="'+(y+14)+
'" class="svg-label">'+count+' · '+Math.round(share*100)+'%</text>';});
return '<svg class="chart" viewBox="0 0 '+W+' '+H+'" role="img" '+
'aria-label="工具调用分布">'+out+'</svg>';}
function heatmapSvg(activity){
var grid=(activity&&activity.grid)||[],dates=(activity&&activity.dates)||[];
if(!grid.length)return '<p class="dim">暂无活动记录。</p>';
var W=720,labelW=64,top=20,cellH=22,cellW=(W-labelW-10)/24;
var H=top+cellH*grid.length+18,peak=1,out='';
grid.forEach(function(row){row.forEach(function(v){
peak=Math.max(peak,cnt(v));});});
[0,6,12,18,23].forEach(function(h){
out+='<text x="'+(labelW+h*cellW+cellW/2)+'" y="13" '+
'text-anchor="middle" class="svg-label">'+h+'时</text>';});
grid.forEach(function(row,r){
var date=esc(String(dates[r]||'').slice(5)),y=top+r*cellH;
out+='<text x="4" y="'+(y+15)+'" class="svg-label">'+date+'</text>';
for(var h=0;h<24;h++){var v=cnt(row[h]);
var op=v?(0.07+0.93*v/peak):0.07;
out+='<rect x="'+(labelW+h*cellW+1)+'" y="'+(y+1)+'" width="'+
(cellW-2)+'" height="'+(cellH-2)+'" rx="3" fill="#00b7ff" '+
'fill-opacity="'+op.toFixed(2)+'"><title>'+date+' '+h+'时 活动 '+v+
'</title></rect>';}});
return '<svg class="chart" viewBox="0 0 '+W+' '+H+'" role="img" '+
'aria-label="智能体活动热力图">'+out+'</svg>';}
function memoryGrowthSvg(memory){
var points=(memory&&memory.points)||[];
if(!points.length)return '<p class="dim">暂无长期记忆数据。</p>';
var W=720,H=190,pad=40,bottom=26,top=14;
var vals=points.map(function(p){return cnt(p.cumulative);});
var peak=Math.max.apply(null,vals.concat([1])),n=points.length;
var coords=vals.map(function(v,i){
return [pad+(W-pad-14)*(n>1?i/(n-1):0.5),
top+(peak-v)/peak*(H-top-bottom)];});
var pts=coords.map(function(c){
return c[0].toFixed(1)+','+c[1].toFixed(1);}).join(' ');
var last=coords[coords.length-1];
return '<svg class="chart" viewBox="0 0 '+W+' '+H+'" role="img" '+
'aria-label="记忆增长曲线"><polygon points="'+coords[0][0]+','+
(H-bottom)+' '+pts+' '+last[0]+','+(H-bottom)+
'" fill="#8b5cff" fill-opacity=".22"/>'+
'<polyline fill="none" stroke="#8b5cff" stroke-opacity=".3" '+
'stroke-width="5" points="'+pts+'"/>'+
'<polyline class="trend-line" fill="none" stroke="#8b5cff" '+
'stroke-width="2" points="'+pts+'"/>'+
'<circle cx="'+last[0]+'" cy="'+last[1]+'" r="3.5" fill="#8b5cff">'+
'<title>累计记忆 '+vals[vals.length-1]+' 条</title></circle>'+
'<text x="4" y="'+(top+4)+'" class="svg-label">'+peak+'</text>'+
'<text x="'+pad+'" y="'+(H-6)+'" class="svg-label">'+
esc(String(points[0].date||'').slice(5))+'</text>'+
'<text x="'+(W-14)+'" y="'+(H-6)+'" text-anchor="end" '+
'class="svg-label">'+esc(String(points[n-1].date||'').slice(5))+
' · 累计 '+vals[vals.length-1]+' 条</text></svg>';}
function collabBarsSvg(collab){
var agents=(collab&&collab.agents)||[];
if(!agents.length)return '<p class="dim">暂无协作任务记录。</p>';
var W=720,rowH=26,labelW=170,H=rowH*agents.length+8;
var peak=Math.max.apply(null,agents.map(function(a){
return cnt(a.total);}).concat([1])),out='';
agents.forEach(function(a,i){
var total=cnt(a.total),done=cnt(a.completed),y=6+i*rowH;
var bw=(W-labelW-190)*total/peak,dw=total?bw*done/total:0;
var rate=num(a.success_rate);
out+='<text x="4" y="'+(y+14)+'" class="svg-label">'+
esc(String(a.agent||'').slice(0,24))+'</text>'+
'<rect x="'+labelW+'" y="'+(y+3)+'" width="'+Math.max(2,bw)+
'" height="13" rx="3" fill="#ffb020" fill-opacity=".55"><title>'+
esc(a.agent)+' 共 '+total+' 任务</title></rect>'+
'<rect x="'+labelW+'" y="'+(y+3)+'" width="'+Math.max(0,dw)+
'" height="13" rx="3" fill="#8b5cff" fill-opacity=".9"></rect>'+
'<text x="'+(labelW+bw+8)+'" y="'+(y+14)+'" class="svg-label">'+
total+' · 成功 '+(rate==null?'—':Math.round(rate*100)+'%')+
' · 审计 PASS '+cnt(a.audit_pass)+'/FAIL '+cnt(a.audit_fail)+
'</text>';});
return '<svg class="chart" viewBox="0 0 '+W+' '+H+'" role="img" '+
'aria-label="协作智能体任务量">'+out+'</svg>';}
function perfLineSvg(perf){
var daily=(perf&&perf.daily)||[];
var pts=daily.map(function(p,i){
var r=num(p.success_rate);return r==null?null:[i,Math.min(1,Math.max(0,r))];})
.filter(function(p){return p;});
if(pts.length<2)return '<p class="dim">绩效走势待积累（需至少两天有任务）。</p>';
var W=720,H=170,pad=38,bottom=24,top=12,n=daily.length,out='';
for(var i=0;i<5;i++){var y=top+i*(H-top-bottom)/4;
out+='<line x1="'+pad+'" x2="'+(W-14)+'" y1="'+y+'" y2="'+y+
'" class="gridline"/><text x="4" y="'+(y+4)+'" class="svg-label">'+
(100-i*25)+'%</text>';}
var coords=pts.map(function(p){
return [pad+(W-pad-14)*(n>1?p[0]/(n-1):0.5),
top+(1-p[1])*(H-top-bottom),p[1],daily[p[0]].date];});
out+='<polyline fill="none" stroke="#00d68f" stroke-width="2.2" points="'+
coords.map(function(c){return c[0].toFixed(1)+','+c[1].toFixed(1);})
.join(' ')+'"/>';
coords.forEach(function(c){
out+='<circle cx="'+c[0]+'" cy="'+c[1]+'" r="3" fill="#00d68f"><title>'+
esc(String(c[3]||'').slice(5))+' 成功率 '+Math.round(c[2]*100)+
'%</title></circle>';});
return '<svg class="chart" viewBox="0 0 '+W+' '+H+'" role="img" '+
'aria-label="每日成功率走势">'+out+'</svg>';}
function budgetBarsSvg(budget){
var goals=(budget&&budget.goals)||[];
if(!goals.length)return '<p class="dim">暂无目标预算数据。</p>';
var W=720,rowH=26,labelW=230,H=rowH*goals.length+8,out='';
goals.forEach(function(g,i){
var u=num(g.utilization),ratio=u==null?0:Math.min(1,Math.max(0,u));
var pct=u==null?'—':Math.min(100,Math.max(0,Math.round(u*100)))+'%';
var y=6+i*rowH,bw=(W-labelW-150)*ratio;
var color=ratio>=1?'#ff4d6d':(ratio>=0.8?'#ffb020':'#00b7ff');
out+='<text x="4" y="'+(y+14)+'" class="svg-label">'+
esc(String(g.title||'').slice(0,26))+'</text>'+
'<rect x="'+labelW+'" y="'+(y+3)+'" width="'+(W-labelW-150)+
'" height="13" rx="3" fill="#1d3557"></rect>'+
'<rect x="'+labelW+'" y="'+(y+3)+'" width="'+Math.max(2,bw)+
'" height="13" rx="3" fill="'+color+'" fill-opacity=".9"><title>'+
esc(g.title)+' 利用率 '+pct+
'</title></rect><text x="'+(W-142)+'" y="'+(y+14)+
'" class="svg-label">'+pct+' · '+
cnt(g.steps_used)+'/'+cnt(g.steps_cap)+' 步</text>';});
return '<svg class="chart" viewBox="0 0 '+W+' '+H+'" role="img" '+
'aria-label="目标终身预算利用率">'+out+'</svg>';}
function anomalyListHtml(anomalies){
var items=anomalies||[];
if(!items.length)return '<p class="dim">近窗口未检出趋势异常'+
'（中位数/MAD 稳健口径，只标注不处置）。</p>';
return '<ul class="anomalies">'+items.map(function(a){
return '<li>⚠️ '+esc(a.note)+'</li>';}).join('')+'</ul>';}
function renderCharts(d){
var viz=d.visualization||{},days=cnt(viz.days)||14;
var spark=viz.home_sparkline||{};
document.getElementById('home-spark-label').textContent=
spark.label||('近 '+days+' 天每日完成');
document.getElementById('home-sparkline').innerHTML=
sparkSvg(spark.daily_completed||[]);
var dist=viz.tool_distribution||{},activity=viz.activity||{};
document.getElementById('charts').innerHTML=
'<p class="dim">真实聚合 · 近 '+days+' 天 · 缺失数据源对应图表自动降级</p>'+
'<h3>按日完成量（近 '+days+' 天）</h3>'+
dailyBarSvg(viz.daily_tasks||[])+
'<h3>任务成功率</h3>'+successDonutSvg(viz.success)+
'<h3>工具调用分布</h3>'+
(dist.total?'<p class="dim">共 '+cnt(dist.total)+' 次调用（来源 '+
esc(dist.source)+'）</p>':'')+toolBarsSvg(dist)+
'<h3>智能体活动热力（近 7 天 × 24 小时）</h3>'+
(activity.total?'<p class="dim">活动总量 '+cnt(activity.total)+
'（任务+工具调用）</p>':'')+heatmapSvg(activity)+
'<h3>记忆增长曲线（近 '+days+' 天）</h3>'+
memoryGrowthSvg(viz.memory_growth)+
'<h3>协作：智能体任务量与审计裁决</h3>'+
collabBarsSvg(viz.collaboration)+
'<h3>绩效：每日成功率走势</h3>'+perfLineSvg(viz.performance)+
'<h3>预算：目标终身预算利用率</h3>'+budgetBarsSvg(viz.budget)+
'<h3>趋势异常标注</h3>'+anomalyListHtml(viz.anomalies);}
function trendSvg(points){
var series=[['健康分','#00b7ff',points.map(function(p){
return num(p.health_score);})],
['任务成功率%','#00d68f',points.map(function(p){
var v=num(p.task_success_rate);return v==null?null:v*100;})],
['审计通过率%','#8b5cff',points.map(function(p){
var v=num(p.audit_pass_rate);return v==null?null:v*100;})]]
.filter(function(s){return s[2].some(function(v){return v!=null;});});
if(!points.length||!series.length)
return '<p class="dim">暂无历史指标快照。运行 health/evaluate 后自动落表。</p>';
var W=720,H=210,pad=34,bottom=22,top=12,n=points.length,out='';
for(var i=0;i<5;i++){var y=top+i*(H-top-bottom)/4;
out+='<line x1="'+pad+'" x2="'+(W-14)+'" y1="'+y+'" y2="'+y+
'" class="gridline"/><text x="4" y="'+(y+4)+'" class="svg-label">'+
(100-i*25)+'</text>';}
series.forEach(function(s,idx){
var coords=[];
s[2].forEach(function(v,i){if(v==null)return;
var x=pad+(W-pad-14)*(n>1?i/(n-1):0.5);
var y=top+(100-Math.min(100,Math.max(0,v)))/100*(H-top-bottom);
coords.push([x,y,v]);});
if(coords.length>=2){var pts=coords.map(function(c){
return c[0].toFixed(1)+','+c[1].toFixed(1);}).join(' ');
out+='<polyline fill="none" stroke="'+s[1]+
'" stroke-opacity=".28" stroke-width="5" points="'+pts+'"/>'+
'<polyline class="trend-line" fill="none" stroke="'+s[1]+
'" stroke-width="2" points="'+pts+'"/>';}
var last=coords[coords.length-1];
out+='<circle cx="'+last[0]+'" cy="'+last[1]+'" r="3.5" fill="'+
s[1]+'"><title>'+esc(s[0])+' '+last[2].toFixed(1)+'</title></circle>'+
'<circle class="halo" cx="'+last[0]+'" cy="'+last[1]+
'" r="8" fill="none" stroke="'+s[1]+'" stroke-opacity=".55"/>'+
'<text x="'+(pad+idx*170)+'" y="'+(H-5)+'" class="svg-label" fill="'+
s[1]+'">■ '+esc(s[0])+' '+last[2].toFixed(1)+'</text>';});
return '<svg class="chart" viewBox="0 0 '+W+' '+H+
'" role="img" aria-label="指标趋势图">'+out+'</svg>';}
function topologySvg(topo){
var nodes=(topo&&topo.nodes)||[];
if(!nodes.length)return '<p class="dim">拓扑数据暂不可用。</p>';
var W=720,H=340,cx=W/2,cy=H/2,pos={};
var commander=null,auditor=null,specialists=[];
nodes.forEach(function(n){
if(n.kind==='commander')commander=n;
else if(n.kind==='auditor')auditor=n;else specialists.push(n);});
if(commander)pos[commander.id]=[cx,cy];
if(auditor)pos[auditor.id]=[cx,44];
var ring=specialists.length?specialists:nodes.filter(function(n){
return !pos[n.id];});
ring.forEach(function(n,i){
var a=2*Math.PI*i/Math.max(1,ring.length)-Math.PI/2+Math.PI/Math.max(1,ring.length);
pos[n.id]=[cx+300*Math.cos(a),cy+118*Math.sin(a)+18];});
nodes.forEach(function(n){if(!pos[n.id])pos[n.id]=[cx,cy];});
var out='';
((topo&&topo.edges)||[]).forEach(function(e){
var a=pos[e.from],b=pos[e.to];if(!a||!b)return;
var color=(e.label==='复核'||e.label==='送审'||e.label==='裁决')?
'#8b5cff':'#00b7ff';
out+='<line class="topo-edge" x1="'+a[0]+'" y1="'+a[1]+'" x2="'+
b[0]+'" y2="'+b[1]+'" stroke="'+color+
'" stroke-opacity=".45" stroke-width="1.4"/>'+
'<text x="'+((a[0]+b[0])/2)+'" y="'+((a[1]+b[1])/2-4)+
'" text-anchor="middle" class="svg-label">'+esc(e.label)+'</text>';});
nodes.forEach(function(n){
var p=pos[n.id];
var color=n.kind==='commander'?'#00b7ff':
(n.kind==='auditor'?'#8b5cff':'#00d68f');
var r=(n.kind==='commander'||n.kind==='auditor')?34:27;
out+='<g opacity="'+(n.enabled?'1':'.45')+'">'+
'<circle class="halo" cx="'+p[0]+'" cy="'+p[1]+'" r="'+(r+7)+
'" fill="none" stroke="'+color+'" stroke-opacity=".35"/>'+
'<circle cx="'+p[0]+'" cy="'+p[1]+'" r="'+r+
'" fill="rgba(6,16,40,.94)" stroke="'+color+'" stroke-width="1.8"/>'+
'<text x="'+p[0]+'" y="'+(p[1]-2)+
'" text-anchor="middle" class="topo-name">'+esc(n.name)+'</text>'+
'<text x="'+p[0]+'" y="'+(p[1]+13)+
'" text-anchor="middle" class="svg-label">'+esc(n.role)+
(n.enabled?' · 启用':' · 待启用')+'</text></g>';});
return '<p class="dim">总经理派单 · 专业智能体执行 · 审计员独立复核裁决</p>'+
'<svg class="chart" viewBox="0 0 '+W+' '+H+
'" role="img" aria-label="智能体拓扑图">'+out+'</svg>';}
function statusTag(status){
if(status==='completed'||status==='done')
return '<span class="tag done">已完成</span>';
if(status==='running')return '<span class="tag run">执行中</span>';
if(status==='queued'||status==='pending')
return '<span class="tag wait">排队中</span>';
if(status==='failed')return '<span class="tag fail">失败</span>';
return '<span class="tag wait">'+esc(status||'-')+'</span>';}
function whenText(iso){
var s=String(iso||'');if(s.length<16)return s;
var today=new Date(),pad=function(n){return (n<10?'0':'')+n;};
var todayStr=today.getFullYear()+'-'+pad(today.getMonth()+1)+'-'+
pad(today.getDate());
return (s.slice(0,10)===todayStr?'今天 ':'')+s.slice(5,16).replace('T',' ');}
/* 详情底部抽屉：数据只来自已鉴权的 overview 聚合，全部 esc() 转义；
审批决定仍走既有二次确认 + 哈希校验接口，抽屉不新增写路径。 */
var lastOverview=null;
function kvRows(rows){return '<div class="kv">'+rows.map(function(r){
return '<div class="k">'+esc(r[0])+'</div><div class="v">'+
esc(r[1]==null||r[1]===''?'—':r[1])+'</div>';}).join('')+'</div>';}
function openSheet(html){
var sheet=document.getElementById('detail-sheet');
document.getElementById('sheet-body').innerHTML=html;
sheet.hidden=false;
document.getElementById('sheet-mask').classList.add('open');
requestAnimationFrame(function(){sheet.classList.add('open');});}
function closeSheet(){
var sheet=document.getElementById('detail-sheet');
sheet.classList.remove('open');
document.getElementById('sheet-mask').classList.remove('open');
setTimeout(function(){sheet.hidden=true;},300);}
document.getElementById('sheet-close').addEventListener('click',closeSheet);
document.getElementById('sheet-mask').addEventListener('click',closeSheet);
document.addEventListener('keydown',function(ev){
if(ev.key==='Escape')closeSheet();});
function taskDetail(t){
openSheet('<h2>'+esc(t.goal||'任务详情')+'</h2>'+
'<div class="meta">'+statusTag(t.status)+
(t.verdict?' <span class="dim">审计 '+esc(t.verdict)+'</span>':'')+'</div>'+
kvRows([['任务 ID',t.task_id],['来源',t.source],
['路由智能体',t.routed_agent],['执行智能体',t.executor_agent],
['工具',t.tool_id],['审计结论',t.verdict],['审计 ID',t.audit_id],
['创建时间',whenText(t.created_at)]])+
(t.summary?'<h3>结果摘要</h3><pre>'+esc(t.summary)+'</pre>':'')+
(t.output_preview?'<h3>产出预览</h3><pre>'+
esc(t.output_preview)+'</pre>':'')+
'<p class="dim">详情为只读聚合（摘要/产出有界截断），不构成授权。</p>');}
function queueDetail(t){
openSheet('<h2>'+esc(t.title||t.text||'队列任务')+'</h2>'+
'<div class="meta">'+statusTag(t.status)+'</div>'+
kvRows([['队列 ID',t.queue_id],['来源',t.source],
['优先级',t.priority],['状态',t.status],
['入队时间',whenText(t.created_at)],
['可执行时间',t.available_at?whenText(t.available_at):'立即'],
['尝试次数',t.attempts],['结果状态',t.result_status],
['审计结论',t.verdict]])+
(t.payload?'<h3>任务内容</h3><pre>'+esc(t.payload)+'</pre>':'')+
(t.summary?'<h3>结果摘要</h3><pre>'+esc(t.summary)+'</pre>':'')+
'<p class="dim">队列管理用 tools/queue.py；详情只读。</p>');}
function approvalDetail(r){
var truncated=String(r.diff_preview||'').indexOf('diff truncated')>=0;
openSheet('<h2>写请求审批</h2>'+
'<div class="meta"><span class="tag wait">待审批</span> '+
'<span class="dim">'+esc(r.agent_id)+' 提交</span></div>'+
kvRows([['目标路径',r.path],['说明',r.summary],
['提交时间',r.created_at?whenText(r.created_at):'—'],
['过期时间',r.expires_at],
['content_sha256',r.content_sha256],
['base_sha256',r.base_sha256||'（新文件）']])+
(truncated?'<p class="warn">⚠️ diff 已截断（头尾展示），批准前请核对哈希或用 CLI 复核全文</p>':'')+
'<h3>变更 diff</h3><pre class="diff">'+
esc(r.diff_preview||'(无 diff)')+'</pre>'+
'<p class="dim">批准仅作决定，执行仍由智能体工具一次性完成；决定须二次确认并校验内容哈希。</p>'+
'<div class="actions">'+
'<button class="act" type="button" data-approve="'+esc(r.request_id)+
'" data-hash="'+esc(r.content_sha256||'')+'">✅ 批准</button>'+
'<button class="act danger" type="button" data-reject="'+
esc(r.request_id)+'" data-hash="'+esc(r.content_sha256||'')+
'">⛔ 拒绝</button></div>');}
document.body.addEventListener('click',function(ev){
var tr=ev.target.closest('[data-task-idx]');
if(tr&&lastOverview){var t=(lastOverview.tasks||[])[Number(
tr.getAttribute('data-task-idx'))];if(t)taskDetail(t);return;}
var qr=ev.target.closest('[data-queue-idx]');
if(qr&&lastOverview){var q=((lastOverview.queue||{}).tasks||[])[Number(
qr.getAttribute('data-queue-idx'))];if(q)queueDetail(q);return;}
var ap=ev.target.closest('[data-approval-idx]');
if(ap&&lastOverview){var r=((lastOverview.approvals||{}).requests||[])[Number(
ap.getAttribute('data-approval-idx'))];if(r)approvalDetail(r);}});
function initFolding(){
document.querySelectorAll('#view-workbench .card h2').forEach(function(h){
if(h.querySelector('.fold'))return;
var btn=document.createElement('button');
btn.type='button';btn.className='fold';btn.textContent='▾';
btn.setAttribute('aria-label','折叠/展开区块');
btn.addEventListener('click',function(){
var card=h.closest('.card');card.classList.toggle('folded');
btn.textContent=card.classList.contains('folded')?'▸':'▾';});
h.appendChild(btn);});}
function setAllFolded(folded){
document.querySelectorAll('#view-workbench .card').forEach(function(c){
c.classList.toggle('folded',folded);
var b=c.querySelector('.fold');if(b)b.textContent=folded?'▸':'▾';});}
document.getElementById('wb-expand').addEventListener('click',
function(){setAllFolded(false);});
document.getElementById('wb-collapse').addEventListener('click',
function(){setAllFolded(true);});
document.getElementById('wb-search').addEventListener('input',function(ev){
var q=ev.target.value.trim().toLowerCase(),shown=0;
document.querySelectorAll('#view-workbench .card').forEach(function(c){
var hit=!q||c.textContent.toLowerCase().indexOf(q)>=0;
c.classList.toggle('hidden-by-search',!hit);
if(hit){shown++;if(q){c.classList.remove('folded');
var b=c.querySelector('.fold');if(b)b.textContent='▾';}}});
var note=document.getElementById('wb-search-note');
note.hidden=!q;
note.textContent=q?('匹配 '+shown+' 个区块（清空搜索恢复全部）'):'';});
function renderBriefing(d){
var b=d.briefing||{},el=document.getElementById('briefing');
if(!el)return;el.setAttribute('aria-busy','false');
if(b.error||!b.health){el.innerHTML=
'<p class="dim">⚠️ 简报聚合不可用，不编造数据。</p>';return;}
var h=b.health||{},a=b.alerts||{},ap=b.approvals||{},
q=(b.queue||{}).counts,g=b.goals||{},t=b.tasks||{};
function n(v){return v==null?'-':v;}
var rows=[['健康分',n(h.score)+'（'+esc(h.status||'unknown')+'）'],
['未确认告警',n(a.unacknowledged)+'（critical '+
n(a.critical_unacknowledged)+'）'],
['待审批',n(ap.pending)],
['队列',q?('排队 '+(q.queued||0)+' · 执行中 '+(q.running||0)):
'数据不可读'],
['目标进行中',n(g.running)],
['今日完成/失败',t.today?(t.today.completed+'/'+t.today.failed):
'数据不可读']];
var html=table(['项','值'],rows.map(function(r){
return '<tr><td>'+esc(r[0])+'</td><td>'+esc(r[1])+'</td></tr>';}));
var sug=b.suggestions||[];
if(sug.length)html+='<p class="dim">今日建议：'+
sug.map(function(x){return esc(x);}).join('；')+'</p>';
var dsources=b.data_sources||{},bad=Object.keys(dsources).filter(
function(k){return dsources[k]==='unavailable';});
if(bad.length)html+='<p class="warn">⚠️ 数据不可读：'+
esc(bad.join('、'))+'（数值以 - 表示，不编造）</p>';
el.innerHTML=html;}
function renderTemplates(d){
var el=document.getElementById('template-list');if(!el)return;
var list=((d.templates||{}).templates)||[];
if(!list.length){el.innerHTML=(d.templates||{}).custom_error?
'<p class="warn">⚠️ 模板库不可用：'+
esc(d.templates.custom_error)+'（不编造模板）</p>':
'<p class="dim">暂无模板数据。</p>';return;}
el.innerHTML=list.map(function(t,i){
var ps=(t.params||[]).map(function(p){
return p.name+(p.required?'*':'');}).join('、');
return '<div class="task-row tappable" data-template-idx="'+i+
'" role="button" tabindex="0" aria-label="填入模板">'+
'<span>⚡</span><span>'+esc(t.title)+
' <span class="dim">'+esc(t.category)+
(ps?' · '+esc(ps):'')+(t.builtin?'':' ·自定义')+'</span></span>'+
(t.risk==='approval'?'<span class="tag wait">需审批</span>':'')+
'<span class="chev">›</span></div>';}).join('')+
(((d.templates||{}).custom_error)?
'<p class="warn">⚠️ 自定义模板不可用：'+
esc(d.templates.custom_error)+'</p>':'');}
function renderHome(d){
var home=d.home||{};
document.getElementById('greeting').textContent=
home.greeting||'你好，兄弟！';
var sys=document.getElementById('sys-state');
sys.textContent=home.system_ok?'● 系统正常运行中':
'● 健康状态 '+esc(home.health_status||'unknown');
sys.className='sys-ok'+(home.system_ok?'':' sys-bad');
document.getElementById('st-today').textContent=
home.today_completed==null?'-':home.today_completed;
document.getElementById('st-running').textContent=
home.in_progress==null?'-':home.in_progress;
document.getElementById('st-rate').textContent=
home.success_rate==null?'-':Math.round(home.success_rate*100)+'%';
document.getElementById('st-health').textContent=
home.health_score==null?'-':home.health_score;
var unack=home.unacknowledged_alerts;
['bell-badge','nav-badge'].forEach(function(id){
var b=document.getElementById(id);
b.hidden=!unack;b.textContent=unack>99?'99+':unack;});
var rows=(d.tasks||[]).slice(0,5).map(function(t,i){
var icon=t.status==='completed'?'✅':
(t.status==='failed'?'⛔':'🔄');
return '<div class="task-row tappable" data-task-idx="'+i+
'" role="button" tabindex="0" aria-label="查看任务详情"><span>'+icon+
'</span><span>'+esc(String(t.goal||'').slice(0,42))+'</span>'+
'<span class="when">'+esc(whenText(t.created_at))+'</span>'+
statusTag(t.status)+'<span class="chev">›</span></div>';});
document.getElementById('recent-tasks').innerHTML=rows.length?
rows.join(''):(d.tasks_state==='unavailable'?
'<p class="dim">⚠️ 任务数据不可读（unavailable），不编造记录。</p>':
'<p class="dim">暂无任务，点「开始任务」派第一单。</p>');
renderBriefing(d);renderTemplates(d);
document.getElementById('mine-status').innerHTML=table(['项','值'],[
['健康分',home.health_score==null?'-':home.health_score],
['健康状态',home.health_status||'unknown'],
['今日完成任务',home.today_completed==null?'-':home.today_completed],
['进行中任务',home.in_progress==null?'-':home.in_progress],
['未确认告警',unack==null?'-':unack],
['待审批',(d.approvals||{}).pending==null?'-':(d.approvals||{}).pending],
['模型来源',(d.model||{}).source_label||'Mock（本地模型未启用）'],
['数据生成时间',d.generated_at||'-']].map(function(r){
return '<tr><td>'+esc(r[0])+'</td><td>'+esc(r[1])+'</td></tr>';}));}
function render(d){
lastOverview=d;
['recent-tasks','charts','alerts','approvals'].forEach(function(id){
var el=document.getElementById(id);
if(el)el.setAttribute('aria-busy','false');});
renderHome(d);
renderCharts(d);
document.getElementById('generated').textContent='生成时间 '+d.generated_at;
var health=d.health||{},alerts=d.alerts||{},ev=d.evaluation||{},
tasks=(ev.tasks||{}),rate=tasks.success_rate;
var kpis=[['健康分 HEALTH',health.score==null?'-':health.score],
['未确认告警 ALERTS',alerts.unacknowledged==null?'-':alerts.unacknowledged],
['待审批 APPROVALS',(d.approvals||{}).pending==null?'-':(d.approvals||{}).pending],
['任务成功率 SUCCESS',rate==null?'-':Math.round(rate*100)+'%'],
['长期记忆 MEMORY',(d.memory||{}).count==null?'-':(d.memory||{}).count],
['自主目标 GOALS',d.goals_total==null?'-':d.goals_total],
['技能 SKILLS',((d.skills||{}).skills||[]).length],
['插件 PLUGINS',((d.plugins||{}).enabled_count||0)+'/'+
(((d.plugins||{}).plugins||[]).length)]];
document.getElementById('kpis').innerHTML=kpis.map(function(k){
return '<div class="kpi"><div class="k">'+esc(k[0])+
'</div><div class="v">'+esc(k[1])+'</div></div>';}).join('');
var trends=d.trends||{};
document.getElementById('trends').innerHTML=
'<p class="dim">历史快照 '+esc(trends.count||0)+' 条（展示最近 '+
esc((trends.points||[]).length)+' 条）</p>'+
trendSvg(trends.points||[]);
document.getElementById('topology').innerHTML=topologySvg(d.topology||{});
document.getElementById('health').innerHTML=table(['检查项','状态','详情'],
(health.checks||[]).map(function(c){
var cls=c.status==='ok'?'ok':(c.status==='warn'?'warn':'bad');
return '<tr><td>'+esc(c.name)+'</td><td class="'+cls+'">'+
esc(c.status)+'</td><td>'+esc(c.detail)+'</td></tr>';}));
var queue=d.queue||{},qc=queue.counts||{};
document.getElementById('queue').innerHTML=
'<p class="dim">排队 '+esc(qc.queued||0)+' · 执行中 '+esc(qc.running||0)+
' · 已完成 '+esc(qc.done||0)+' · 失败 '+esc(qc.failed||0)+
'（管理用 tools/queue.py）</p>'+table(['任务','优先级','状态','入队',''],
(queue.tasks||[]).map(function(t,i){
return '<tr><td>'+esc(String(t.title||'').slice(0,42))+
'</td><td>'+esc(t.priority)+'</td><td>'+statusTag(t.status)+
'</td><td>'+esc(whenText(t.created_at))+
'</td><td><button class="act" type="button" data-queue-idx="'+i+
'">详情</button></td></tr>';}));
var sched=d.scheduler||{};
document.getElementById('scheduler').innerHTML=
(!sched.last_tick_at?
'<p class="dim">从未 tick（自动调度未挂载，可选）。生成挂载脚本：'+
'py tools\\scheduler_setup.py scripts，审阅后自己运行 '+
'data\\install_scheduler_task.ps1（每 5 分钟 tick）。</p>':
'<p class="dim">'+(sched.stale?'<span class="bad">⚠ 已停滞</span>':
'<span class="ok">✅ 正常</span>')+
' · 上次 tick '+esc(String(sched.last_tick_at).slice(0,19))+
'（'+esc(Math.floor((sched.age_seconds||0)/60))+' 分钟前）'+
' · 下次预计 '+esc(String(sched.next_expected_at||'-').slice(0,19))+
' · 来源 '+esc(sched.last_source||'-')+
' / '+esc(sched.last_status||'-')+
' · 心跳 '+esc(sched.heartbeat_count||0)+' 条</p>'+
'<p class="dim">'+esc(sched.last_detail||'')+'</p>');
var rules=d.rules||{};
document.getElementById('rules').innerHTML=
'<p class="dim">规则 '+esc(rules.enabled_count||0)+'/'+
esc(rules.total||0)+' 启用（管理用 tools/rules.py）</p>'+
table(['规则','事件','动作','状态','已触发'],
(rules.rules||[]).map(function(r){
return '<tr><td>'+esc(r.name)+'</td><td>'+esc(r.event_type)+
'</td><td>'+esc(r.action_type)+'</td><td>'+
(r.enabled?'<span class="ok">已启用</span>':'已禁用')+
'</td><td>'+esc(r.trigger_count||0)+'</td></tr>';}));
var unackList=(alerts.alerts||[]).filter(function(a){
return !a.acknowledged;});
var critCount=unackList.filter(function(a){
return a.severity==='critical';}).length;
document.getElementById('alert-summary').textContent=unackList.length?
('未确认 '+unackList.length+' 条（critical '+critCount+'）'):
'✅ 告警全部已确认';
document.getElementById('ack-all').disabled=!unackList.length;
document.getElementById('ack-critical').disabled=!critCount;
window.__xgUnack=unackList.map(function(a){
return {id:a.alert_id,severity:a.severity};});
document.getElementById('alerts').innerHTML=table(
['级别','来源','消息','次数','操作'],
(alerts.alerts||[]).map(function(a){
var act=a.acknowledged?'<span class="dim">已确认</span>':
'<button class="act" type="button" data-ack="'+esc(a.alert_id)+
'">确认</button>';
return '<tr><td>'+esc(a.severity)+'</td><td>'+esc(a.source)+'/'+
esc(a.category)+'</td><td>'+esc(a.message)+'</td><td>'+
esc(a.occurrences||1)+'</td><td>'+act+'</td></tr>';}));
var approvalReqs=(d.approvals||{}).requests||[];
var approvalSig=JSON.stringify(approvalReqs);
if(approvalSig!==window.__xgApprovalSig){
window.__xgApprovalSig=approvalSig;
document.getElementById('approvals').innerHTML=
approvalReqs.length?
approvalReqs.map(function(r,i){
var truncated=String(r.diff_preview||'').indexOf('diff truncated')>=0;
return '<div class="approval"><div class="head">'+
'<span class="tag wait">待审批</span><span class="path">'+esc(r.path)+
'</span></div><p class="dim">'+esc(r.agent_id)+' · '+esc(r.summary)+
(r.created_at?' · 提交 '+esc(whenText(r.created_at)):'')+
' · 过期 '+esc(r.expires_at)+'</p>'+
'<p class="dim">content_sha256 '+esc(String(r.content_sha256||'').slice(0,16))+
'…</p>'+(truncated?'<p class="warn">⚠️ diff 已截断（头尾展示），批准前请核对哈希或用 CLI 复核全文</p>':'')+
'<pre class="diff">'+esc(r.diff_preview||'(无 diff)')+'</pre>'+
'<div class="row"><button class="act" type="button" data-approval-idx="'+i+
'">🔍 详情</button>'+
'<button class="act" type="button" data-approve="'+esc(r.request_id)+
'" data-hash="'+esc(r.content_sha256||'')+'">✅ 批准</button>'+
'<button class="act danger" type="button" data-reject="'+
esc(r.request_id)+'" data-hash="'+esc(r.content_sha256||'')+
'">⛔ 拒绝</button></div></div>';}).join('')
:'<p class="dim">审批队列为空（批准仅作决定，执行仍由智能体工具一次性完成）</p>';
}
document.getElementById('tasks').innerHTML=(d.tasks_state==='unavailable'?'<p class="dim">⚠️ 任务数据不可读（unavailable）。</p>':table(
['目标','路由','工具','状态','审计','时间',''],
(d.tasks||[]).map(function(t,i){
return '<tr><td>'+esc(String(t.goal||'').slice(0,60))+
'</td><td>'+esc(t.routed_agent)+
'</td><td>'+esc(t.tool_id||'-')+'</td><td>'+statusTag(t.status)+
'</td><td>'+esc(t.verdict||'-')+'</td><td>'+
esc(whenText(t.created_at))+
'</td><td><button class="act" type="button" data-task-idx="'+i+
'">详情</button></td></tr>';})));
document.getElementById('goals').innerHTML=
(d.goals_state==='unavailable'?
'<p class="dim">⚠️ 目标数据不可读（unavailable）。</p>':table(
['目标','状态','步数','审计','更新'],
(d.goals||[]).map(function(g){
return '<tr><td>'+esc(g.title)+'</td><td>'+esc(g.status)+
'</td><td>'+esc(g.steps_used)+'/'+esc(g.max_steps)+'</td><td>'+
esc(g.verdict||'-')+'</td><td>'+esc(g.updated_at)+'</td></tr>';})));
document.getElementById('memory').innerHTML=
((d.memory||{}).state==='unavailable'?
'<p class="dim">⚠️ 记忆数据不可读（unavailable）。</p>':
table(['记忆','重要性','时间'],
((d.memory||{}).recent||[]).map(function(m){
return '<tr><td>'+esc(String(m.content||'').slice(0,160))+
'</td><td>'+esc(m.importance)+'</td><td>'+esc(m.created_at)+
'</td></tr>';})));
document.getElementById('skills').innerHTML=table(['技能','分类','版本','评分','状态','触发词'],
(((d.skills||{}).skills)||[]).map(function(s){
return '<tr><td>'+esc(s.title||s.name)+'</td><td>'+esc(s.category||'通用')+
'</td><td>v'+esc(s.version||'1.0.0')+'</td><td>'+esc(s.rating)+'</td><td>'+
(s.enabled?'<span class="ok">已启用</span>':'未启用')+'</td><td>'+
esc((Array.isArray(s.triggers)?s.triggers:[]).join('、'))+'</td></tr>';}));
document.getElementById('plugins').innerHTML=table(['插件','分类','评分','版本','状态','工具','依赖','今日调用'],
(((d.plugins||{}).plugins)||[]).map(function(p){
return '<tr><td>'+esc(p.title||p.name)+'</td><td>'+esc(p.category||'通用')+
'</td><td>'+esc(p.rating)+'</td><td>'+esc(p.version)+
'</td><td>'+(p.enabled?'<span class="ok">已启用</span>':'默认禁用')+
'</td><td>'+esc((p.tools||[]).map(function(t){
return t.tool_id||t;}).join('、'))+'</td><td>'+esc(((p.dependencies||[]).map(
function(dep){return dep.name||dep;}).join('、'))||'无')+'</td><td>'+
esc(((p.usage_today||{}).calls)||0)+'</td></tr>';}));
}
/* 轮询节流：30 秒基线；请求在途不重叠；页面隐藏/离线暂停，
回前台立即补刷；连续失败指数退避（上限 120 秒），成功恢复基线。 */
var POLL_MS=30000,refreshInFlight=false,refreshFailures=0,pollTimer=null;
function setLiveState(text,paused){
var el=document.getElementById('live-state');
if(el)el.textContent=text;
var dot=document.getElementById('live-dot');
if(dot)dot.classList.toggle('paused',!!paused);}
function schedulePoll(delay){
if(pollTimer)clearTimeout(pollTimer);
pollTimer=setTimeout(function(){refresh();},delay);}
function refresh(){
if(refreshInFlight)return Promise.resolve();
if(document.hidden){setLiveState('已暂停（页面在后台）',true);
schedulePoll(POLL_MS);return Promise.resolve();}
refreshInFlight=true;
return api('/api/overview').then(function(d){
refreshFailures=0;render(d);
setLiveState('实时刷新中（30 秒）',false);
schedulePoll(POLL_MS);}).catch(function(e){
refreshFailures++;
var backoff=Math.min(120000,POLL_MS*Math.pow(2,refreshFailures-1));
document.getElementById('generated').textContent='加载失败：'+e.message;
setLiveState('刷新失败，'+Math.round(backoff/1000)+' 秒后重试',true);
schedulePoll(backoff);}).then(function(){refreshInFlight=false;});}
document.getElementById('refresh').addEventListener('click',function(){
refreshFailures=0;refresh();});
document.addEventListener('visibilitychange',function(){
if(document.hidden){setLiveState('已暂停（页面在后台）',true);}
else{refreshFailures=0;refresh();}});
window.addEventListener('offline',function(){
setLiveState('离线，等待网络恢复',true);});
window.addEventListener('online',function(){
refreshFailures=0;refresh();});
document.body.addEventListener('click',function(ev){
var ack=ev.target.getAttribute('data-ack');
var approve=ev.target.getAttribute('data-approve');
var reject=ev.target.getAttribute('data-reject');
if(ack){api('/api/alerts/ack',{method:'POST',body:{alert_id:ack}})
.then(refresh).catch(function(e){alert(e.message);});}
if(approve||reject){
var id=approve||reject,ok=!!approve,hash=ev.target.getAttribute('data-hash')||'';
var req=((lastOverview&&lastOverview.approvals||{}).requests||[])
.filter(function(r){return r.request_id===id;})[0]||{};
var label='路径：'+(req.path||'(未知)')+
'\\ncontent_sha256：'+String(req.content_sha256||hash).slice(0,16)+'…';
if(!confirm((ok?'确认批准该写请求？批准后由智能体工具一次性执行。'
:'确认拒绝该写请求？')+'\\n'+label))return;
api('/api/approvals/decide',{method:'POST',
body:{request_id:id,approve:ok,confirm:true,expected_content_sha256:hash}})
.then(function(){closeSheet();refresh();})
.catch(function(e){alert(e.message);});}});
function ackMany(ids){
if(!ids.length)return;
var chain=Promise.resolve(),done=0;
ids.forEach(function(id){chain=chain.then(function(){
return api('/api/alerts/ack',{method:'POST',body:{alert_id:id}})
.then(function(){done++;}).catch(function(){});});});
chain.then(function(){refresh();});}
document.getElementById('ack-all').addEventListener('click',function(){
var ids=(window.__xgUnack||[]).map(function(a){return a.id;});
if(ids.length&&confirm('确认全部 '+ids.length+' 条未确认告警？'))
ackMany(ids);});
document.getElementById('ack-critical').addEventListener('click',function(){
var ids=(window.__xgUnack||[]).filter(function(a){
return a.severity==='critical';}).map(function(a){return a.id;});
if(ids.length&&confirm('确认 '+ids.length+' 条 critical 告警？'))
ackMany(ids);});
var chatBusy=false;
function typeInto(el,text){
var reduced=false;
try{reduced=window.matchMedia(
'(prefers-reduced-motion: reduce)').matches;}catch(e){}
var full=String(text||'');
if(reduced||full.length>4000){el.textContent=full;return;}
var i=0,step=Math.max(2,Math.ceil(full.length/90));
el.textContent='';
var caret=document.createElement('span');caret.className='typing-caret';
el.appendChild(caret);
var timer=setInterval(function(){
i=Math.min(full.length,i+step);
el.textContent=full.slice(0,i);el.appendChild(caret);
if(i>=full.length){clearInterval(timer);caret.remove();}},18);}
function sendChat(text){
if(chatBusy||!text)return;
chatBusy=true;
var state=document.getElementById('chat-state');
var cards=document.getElementById('chat-cards');
var card=document.createElement('div');card.className='chat-card';
card.innerHTML='<div class="q">🧑 '+esc(text)+'</div>'+
'<div class="meta"><span class="tag run">执行中…</span></div>';
cards.insertBefore(card,cards.firstChild);
while(cards.children.length>10)cards.removeChild(cards.lastChild);
state.textContent='执行中…';
api('/api/chat',{method:'POST',body:{text:text}}).then(function(r){
var tag=r.status==='completed'?'<span class="tag done">已完成</span>':
(r.status==='failed'?'<span class="tag fail">失败</span>':
'<span class="tag wait">'+esc(r.status)+'</span>');
card.innerHTML='<div class="q">🧑 '+esc(text)+'</div>'+
'<div class="meta">'+tag+
(r.model_label?'<span class="dim">模型 '+esc(r.model_label)+'</span>':'')+
(r.verdict?'<span class="dim">审计 '+esc(r.verdict)+'</span>':'')+
(r.audit_id?'<span class="dim">审计ID '+esc(r.audit_id)+'</span>':'')+
'</div><pre></pre>'+
((r.suggestions&&r.suggestions.length)?
'<div class="dim" style="margin-top:8px">下一步建议：'+
r.suggestions.map(function(x){return esc(x);}).join('；')+'</div>':'');
typeInto(card.querySelector('pre'),
r.summary+(r.output?'\\n--- 产出 ---\\n'+r.output:''));
state.textContent='状态 '+r.status+(r.verdict?' · 审计 '+r.verdict:'');
refresh();}).catch(function(e){
card.innerHTML='<div class="q">🧑 '+esc(text)+'</div>'+
'<div class="meta"><span class="tag fail">失败</span></div>'+
'<pre></pre>';
card.querySelector('pre').textContent=e.message;
state.textContent='失败：'+e.message;})
.then(function(){chatBusy=false;});}
document.getElementById('chat-send').addEventListener('click',function(){
sendChat(document.getElementById('chat-text').value.trim());});
document.body.addEventListener('click',function(ev){
var chip=ev.target.closest('[data-quick]');
if(chip){showView('publish');
document.getElementById('chat-text').value=
chip.getAttribute('data-quick');
sendChat(chip.getAttribute('data-quick'));}
var tpl=ev.target.closest('[data-template-idx]');
if(tpl&&lastOverview){
var t=((lastOverview.templates||{}).templates||[])
[Number(tpl.getAttribute('data-template-idx'))];
if(t){var text=t.prompt_template||'';
(t.params||[]).forEach(function(p){
if(p.default!=null)text=text.split('{'+p.name+'}')
.join(String(p.default));});
var box=document.getElementById('chat-text');
box.value=text;box.focus();
document.getElementById('chat-state').textContent=
'已填入模板「'+t.title+'」，改好参数后点发送'+
(t.risk==='approval'?'（需审批）':'');}}});
initFolding();syncAppearance();
refresh();
})();
</script></body></html>
"""
# 页脚版本号以包 __version__ 为唯一版本源注入。
from . import __version__ as _XG_VERSION  # noqa: E402

_PAGE = _PAGE.replace("__XG_VERSION__", _XG_VERSION)

_UNAUTHORIZED_PAGE = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>本地控制台 · 需要 token</title></head><body>
<h1>需要 token</h1><p>请使用启动时打印的带 token 地址打开控制台。</p>
</body></html>
"""


# ------------------------------------------------------------------ 服务
def _token_acceptable(token) -> bool:
    """注入 token 熵要求（R4）：生成 token 为 token_urlsafe(32)
    （43 字符）；注入 token 须 >=32 字符，或 >=24 字符且
    >=3 类字符、>=16 个不同字符（等价熵口径，兼容既有
    27/29 字符测试注入；32 字符全同串仍按长度放行属残余，
    生成路径永不产生）。"""
    if not isinstance(token, str):
        return False
    if len(token) >= 32:
        return True
    if len(token) < 24:
        return False
    classes = sum((
        any(ch.islower() for ch in token),
        any(ch.isupper() for ch in token),
        any(ch.isdigit() for ch in token),
        any(not ch.isalnum() for ch in token)))
    return classes >= 3 and len(set(token)) >= 16


class LocalConsoleServer:
    """127.0.0.1 本地控制台服务（手动运行，默认不自启）。"""

    def __init__(self, *, root: Path | None = None,
                 data_dir: Path | None = None,
                 port: int = 0, token: str | None = None,
                 host: str = BIND_HOST,
                 enable_local_model: bool = False,
                 local_model: str = "llama3.1",
                 local_model_transport=None):
        if host != BIND_HOST:
            raise ConsoleError(
                f"local console binds {BIND_HOST} only; "
                f"refused host={host!r}")
        if type(port) is not int or not 0 <= port <= 65535:
            raise ConsoleError("port must be an integer 0..65535")
        self.root = Path(root) if root else ROOT
        self.data_dir = (Path(data_dir) if data_dir
                         else self.root / "data")
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.token = token or secrets.token_urlsafe(32)
        if not _token_acceptable(self.token):
            raise ConsoleError(
                "console token too weak: injected token must be "
                ">=32 chars, or >=24 chars with >=3 character "
                "classes and >=16 distinct characters")
        if self.data_dir.is_symlink():
            raise ConsoleError("data_dir must not be a symlink")
        if (self.data_dir / "console_audit.sqlite3").is_symlink():
            raise ConsoleError("console audit db must not be a symlink")
        self.audit = ConsoleAudit(self.data_dir / "console_audit.sqlite3")
        # 本地模型：默认禁用=Mock；显式启用才连本机 Ollama 回环，
        # 对话总结与总览来源标注同口径。transport 注入仅供测试。
        self.enable_local_model = enable_local_model is True
        self.local_model = local_model
        self._local_model_transport = local_model_transport
        self._chat_service = None
        self._chat_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._semaphore = threading.BoundedSemaphore(32)
        self._failures: list[float] = []
        self._failure_lock = threading.Lock()
        console = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            server_version = "XGConsole/1.0"
            # Socket inactivity timeout: slow-loris clients cannot
            # hold a handler thread (and its connection) forever.
            timeout = SOCKET_TIMEOUT_SECONDS

            def log_message(self, *args):  # 不往 stderr 刷日志
                pass

            def do_GET(self):
                console._handle(self, write=False)

            def do_POST(self):
                console._handle(self, write=True)

            def do_PUT(self):
                console._reject_method(self)

            def do_DELETE(self):
                console._reject_method(self)

            def do_PATCH(self):
                console._reject_method(self)

        class _Httpd(ThreadingHTTPServer):
            daemon_threads = True
            # Windows SO_REUSEADDR would let a local process bind
            # the same port and intercept token traffic.
            allow_reuse_address = False

            def handle_error(self, request, client_address):
                # 客户端提前断开（超限请求体等）不刷堆栈。
                import sys as _sys
                if isinstance(_sys.exc_info()[1],
                              (BrokenPipeError, ConnectionResetError)):
                    return
                super().handle_error(request, client_address)

        self._httpd = _Httpd((BIND_HOST, port), Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{BIND_HOST}:{self.port}/?token={self.token}"

    def start(self) -> None:
        if self._thread is not None:
            raise ConsoleError("console already started")
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, daemon=True,
            name="xg-local-console")
        self._thread.start()

    def serve_forever(self) -> None:
        self._httpd.serve_forever()

    def shutdown(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    # ---------------------------------------------------------- 内部
    def _chat(self):
        if self._chat_service is None:
            from .agent_chat import build_chat_service
            self._chat_service = build_chat_service(
                root=self.root, data_dir=self.data_dir,
                enable_local_model=self.enable_local_model,
                local_model=self.local_model,
                local_model_transport=self._local_model_transport,
                session_id="console")
        return self._chat_service

    def _authorized(self, handler, query: dict) -> bool:
        provided = handler.headers.get(TOKEN_HEADER) or ""
        auth = handler.headers.get("Authorization") or ""
        if not provided and auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        if not provided and handler.command == "GET" \
                and urlparse(handler.path).path == "/":
            # Query token only for the initial page load; APIs
            # require the header (URL tokens leak via history/logs).
            values = query.get("token") or []
            provided = values[0] if values else ""
        # Compare as bytes: compare_digest raises TypeError on
        # non-ASCII str, which must be a 401, never a 500.
        return bool(provided) and hmac.compare_digest(
            provided.encode("utf-8", "surrogatepass"),
            self.token.encode("utf-8", "surrogatepass"))

    def _host_ok(self, handler) -> bool:
        host = (handler.headers.get("Host") or "").strip().lower()
        return host in (BIND_HOST, f"{BIND_HOST}:{self.port}",
                        "localhost", f"localhost:{self.port}")

    def _origin_ok(self, handler) -> bool:
        origin = handler.headers.get("Origin")
        if not origin:
            return True
        return origin in (f"http://{BIND_HOST}:{self.port}",
                          f"http://localhost:{self.port}")

    def _send(self, handler, status: int, body: bytes,
              content_type: str) -> None:
        handler.send_response(status)
        handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Referrer-Policy", "no-referrer")
        handler.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'")
        handler.end_headers()
        handler.wfile.write(body)

    def _record(self, handler, **kwargs) -> bool:
        """记审计；失败在 handler 上打标，_send_json 据此在
        响应标注 audit_failed（R4 M8，不静默）。"""
        ok = self.audit.record(**kwargs)
        if not ok:
            handler._xg_audit_failed = True
        return ok

    def _send_json(self, handler, status: int, payload: dict) -> None:
        if getattr(handler, "_xg_audit_failed", False):
            payload = {**payload, "audit_failed": True}
        self._send(handler, status,
                   json.dumps(payload, ensure_ascii=False,
                              default=str).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _reject_method(self, handler) -> None:
        handler._xg_audit_failed = False
        handler.close_connection = True
        if self._auth_failure_limited():
            return self._send_json(handler, 429,
                                   {"error": "rate limited"})
        self._note_auth_failure()
        self._record(handler, kind="auth_rejected",
                          endpoint=handler.path.split("?")[0][:200],
                          status=405,
                          detail=f"method={handler.command}")
        self._send_json(handler, 405,
                        {"error": "method not allowed"})

    def _auth_failure_limited(self) -> bool:
        now = time.monotonic()
        with self._failure_lock:
            self._failures = [t for t in self._failures
                              if now - t < 60]
            return len(self._failures) >= 30

    def _note_auth_failure(self) -> None:
        with self._failure_lock:
            self._failures.append(time.monotonic())

    def _handle(self, handler, *, write: bool) -> None:
        if not self._semaphore.acquire(blocking=False):
            handler.close_connection = True
            return self._send_json(handler, 503,
                                   {"error": "too many requests"})
        try:
            self._handle_inner(handler, write=write)
        finally:
            self._semaphore.release()

    def _handle_inner(self, handler, *, write: bool) -> None:
        # handler 在 keep-alive 连接上复用，审计失败标记逐请求重置。
        handler._xg_audit_failed = False
        parsed = urlparse(handler.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        kind = "write" if write else "read"
        try:
            if handler.headers.get("Transfer-Encoding"):
                handler.close_connection = True
                return self._send_json(
                    handler, 400, {"error": "transfer-encoding refused"})
            if not self._host_ok(handler):
                handler.close_connection = True
                # bad Host 与坏 token 共用失败限流/采样（R4 M8）：
                # 超限直接 429，不再逐条记审计防洪泛填库。
                if self._auth_failure_limited():
                    return self._send_json(
                        handler, 429, {"error": "rate limited"})
                self._note_auth_failure()
                self._record(handler, kind="auth_rejected", endpoint=path,
                                  status=403, detail="bad host")
                return self._send_json(
                    handler, 403, {"error": "forbidden host"})
            if not self._authorized(handler, query):
                handler.close_connection = True
                if self._auth_failure_limited():
                    return self._send_json(
                        handler, 429, {"error": "rate limited"})
                self._note_auth_failure()
                self._record(handler, kind="auth_rejected", endpoint=path,
                                  status=401, detail="bad token")
                if path == "/" and not write:
                    return self._send(
                        handler, 401,
                        _UNAUTHORIZED_PAGE.encode("utf-8"),
                        "text/html; charset=utf-8")
                return self._send_json(
                    handler, 401, {"error": "unauthorized"})
            if write:
                return self._handle_write(handler, path)
            return self._handle_read(handler, path)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # 接口异常降级为 500，不崩服务
            self._record(handler, kind=kind, endpoint=path, status=500,
                              detail=type(exc).__name__)
            try:
                self._send_json(handler, 500,
                                {"error": type(exc).__name__})
            except Exception:
                pass

    def _handle_read(self, handler, path: str) -> None:
        if path == "/":
            if not self._record(handler, kind="read", endpoint=path,
                                status=200, detail="page"):
                return self._send_json(
                    handler, 503,
                    {"error": "console audit unavailable"})
            return self._send(handler, 200, _PAGE.encode("utf-8"),
                              "text/html; charset=utf-8")
        if path == "/api/overview":
            payload = collect_overview(
                self.root, self.data_dir,
                enable_local_model=self.enable_local_model,
                local_model=self.local_model)
            self._record(handler, kind="read", endpoint=path, status=200,
                              detail="overview")
            return self._send_json(handler, 200, payload)
        if path == "/api/approvals":
            from .write_approval import WriteApprovalGate
            gate = WriteApprovalGate.from_config(
                root=self.root,
                db_path=self.data_dir / "approvals.sqlite3",
                config_path=self.root / "config" / "write_policy.json")
            payload = {"requests": gate.list_requests("pending"),
                       "policy": gate.policy_status()}
            self._record(handler, kind="read", endpoint=path, status=200,
                              detail=f"pending={len(payload['requests'])}")
            return self._send_json(handler, 200, payload)
        self._record(handler, kind="read", endpoint=path, status=404,
                          detail="not found")
        return self._send_json(handler, 404, {"error": "not found"})

    def _read_json_body(self, handler) -> dict:
        length = handler.headers.get("Content-Length")
        if length is None or not re.fullmatch(r"[0-9]{1,9}", length.strip()):
            raise ConsoleError("missing content length")
        size = int(length)
        if size < 0:
            raise ConsoleError("missing content length")
        if size > MAX_BODY_BYTES:
            raise ConsoleError("request body too large")
        content_type = (handler.headers.get("Content-Type") or "")
        media = content_type.split(";")[0].strip().lower()
        if media != "application/json":
            raise ConsoleError("content type must be application/json")
        raw = handler.rfile.read(size) if size else b""
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError,
                RecursionError):
            raise ConsoleError("invalid json body") from None
        if not isinstance(payload, dict):
            raise ConsoleError("json body must be an object")
        try:
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            raise ConsoleError("invalid unicode in body") from None
        return payload

    def _handle_write(self, handler, path: str) -> None:
        # CSRF：自定义头 + 同源 Origin（跨站表单两者都伪造不了）。
        if handler.headers.get(CSRF_HEADER) != "1" \
                or not self._origin_ok(handler):
            if self._auth_failure_limited():
                handler.close_connection = True
                return self._send_json(
                    handler, 429, {"error": "rate limited"})
            self._note_auth_failure()
            self._record(handler, kind="auth_rejected", endpoint=path,
                              status=403, detail="csrf check failed")
            return self._send_json(handler, 403,
                                   {"error": "csrf check failed"})
        try:
            payload = self._read_json_body(handler)
        except ConsoleError as exc:
            status = 413 if "too large" in str(exc) else 400
            self._record(handler, kind="write", endpoint=path,
                              status=status, detail=str(exc))
            return self._send_json(handler, status,
                                   {"error": str(exc)})
        if path == "/api/chat":
            return self._write_chat(handler, payload)
        if path == "/api/alerts/ack":
            return self._write_ack(handler, payload)
        if path == "/api/approvals/decide":
            return self._write_decide(handler, payload)
        self._record(handler, kind="write", endpoint=path, status=404,
                          detail="not found")
        return self._send_json(handler, 404, {"error": "not found"})

    def _write_chat(self, handler, payload: dict) -> None:
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip() \
                or len(text) > MAX_CHAT_CHARS:
            self._record(handler, kind="write", endpoint="/api/chat",
                              status=400, detail="bad text")
            return self._send_json(
                handler, 400,
                {"error": f"text required, max {MAX_CHAT_CHARS} chars"})
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        with self._chat_lock:  # 对话服务非线程安全，串行化
            reply = self._chat().handle_text(text, source="chat")
        result = reply.to_dict()
        if len(result.get("output") or "") > 8000:
            result["output"] = result["output"][:8000] + "\n…（已截断）"
        self._record(handler, 
            kind="write", endpoint="/api/chat", status=200,
            detail=f"chars={len(text)} sha256={digest} "
                   f"status={result.get('status')}")
        return self._send_json(handler, 200, result)

    def _write_ack(self, handler, payload: dict) -> None:
        alert_id = payload.get("alert_id")
        if not isinstance(alert_id, str) or not alert_id.strip() \
                or len(alert_id) > 128:
            self._record(handler, kind="write", endpoint="/api/alerts/ack",
                              status=400, detail="bad alert_id")
            return self._send_json(handler, 400,
                                   {"error": "alert_id required"})
        from .observability import AlertStore
        with self._write_lock:
            ok = AlertStore(self.data_dir / "agent_state.sqlite3") \
                .acknowledge(alert_id)
        self._record(handler, kind="write", endpoint="/api/alerts/ack",
                          status=200 if ok else 404,
                          detail=f"alert_id={alert_id} ok={ok}")
        return self._send_json(
            handler, 200 if ok else 404,
            {"ok": ok, "alert_id": alert_id})

    def _write_decide(self, handler, payload: dict) -> None:
        request_id = payload.get("request_id")
        approve = payload.get("approve")
        # 二次确认：页面确认框之外，服务端再验 confirm 标志。
        if payload.get("confirm") is not True:
            self._record(handler, kind="write",
                              endpoint="/api/approvals/decide",
                              status=400, detail="confirm required")
            return self._send_json(
                handler, 400,
                {"error": "second confirmation required"})
        if not isinstance(request_id, str) \
                or not request_id.strip() or len(request_id) > 128 \
                or type(approve) is not bool:
            self._record(handler, kind="write",
                              endpoint="/api/approvals/decide",
                              status=400, detail="bad request")
            return self._send_json(
                handler, 400,
                {"error": "request_id and approve(bool) required"})
        from .write_approval import WriteApprovalError, WriteApprovalGate
        gate = WriteApprovalGate.from_config(
            root=self.root,
            db_path=self.data_dir / "approvals.sqlite3",
            config_path=self.root / "config" / "write_policy.json")
        expected = payload.get("expected_content_sha256")
        if not isinstance(expected, str) or not re.fullmatch(
                r"[0-9a-f]{64}", expected):
            self._record(handler, kind="write",
                              endpoint="/api/approvals/decide",
                              status=400,
                              detail="expected hash required")
            return self._send_json(
                handler, 400,
                {"error": "expected_content_sha256 required; "
                          "review the diff first"})
        try:
            with self._write_lock:
                request = gate.decide(
                    request_id, approve=approve, decided_by="console",
                    expected_content_sha256=expected)
        except WriteApprovalError as exc:
            self._record(handler, kind="write",
                              endpoint="/api/approvals/decide",
                              status=409,
                              detail=f"request_id={request_id} "
                                     f"refused={exc}")
            return self._send_json(handler, 409, {"error": str(exc)})
        self._record(handler, 
            kind="write", endpoint="/api/approvals/decide", status=200,
            detail=f"request_id={request_id} "
                   f"status={request['status']}")
        return self._send_json(handler, 200, {"request": request})
