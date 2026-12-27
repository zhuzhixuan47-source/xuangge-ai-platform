#!/usr/bin/env python3
"""Local platform dashboard generator (static HTML, offline, zero cost).

    py tools\\dashboard.py                 (Windows, repo root)
    python3 tools/dashboard.py            (Linux)
    py tools\\dashboard.py --output data\\dashboard.html

Writes one self-contained HTML file (inline CSS/SVG/JS only: no CDN, no
fonts, no external scripts, no server) to ``data/dashboard.html`` by default and
prints its path; open it in any browser, offline. Content: platform
status (reusing ``platform_status.collect_status``), agent command
section (roles / recent tasks / memory / pending approvals / scheduler,
read-only), paper-trading
accounts from ``data/paper_trading/*.json``, multi-strategy backtest
comparison over ``data/candles/*.json`` (``strategies.compare_strategies``
plus a pure-SVG price curve), the latest persisted paper replay from
``data/paper_replay.sqlite3`` (position/equity curve, scorecard and risk
summary), and the recent tool-audit summary when an
audit DB exists. Missing/corrupt data degrades to an explicit
"未启用/暂无数据" note instead of failing. Everything shown is
simulated/paper state -- never live trading, never credentials (env
vars are reported as present/absent booleans only, via platform_status).
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from platform_status import collect_status  # noqa: E402

# Simulated position sizing for the backtest table: ~5,000 USDT notional
# per strategy entry, matching the earlier BTC qty=0.1 convention.
TARGET_NOTIONAL = 5_000.0
MIN_CANDLES = 30


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _finite_float(value) -> float | None:
    """Coerce untrusted stored data to a finite float, else None.

    Stored values (SQLite/JSON) may be strings holding markup; numeric
    fields must never be interpolated raw (stored XSS) nor crash the
    render. Booleans and non-finite values are not valid numbers here.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _num(value, digits: int = 2) -> str:
    number = _finite_float(value)
    if number is None:
        return "-"
    return f"{number:,.{digits}f}"


def _count(value) -> str:
    """Integer count display; non-numeric stored values degrade to '-'."""
    number = _finite_float(value)
    if number is None:
        return "-"
    return f"{int(number):,}"


def _text(value, limit: int | None = None) -> str:
    text = "" if value is None else str(value)
    return _esc(text[:limit] if limit else text)


def _len(value) -> str:
    try:
        return _count(len(value))
    except TypeError:
        return "-"


def _pct_points(value) -> str:
    """Percent-points input (12.3 means 12.3%): paper/backtest returns."""
    number = _finite_float(value)
    if number is None:
        return "-"
    cls = "pos" if number > 0 else "neg" if number < 0 else ""
    return f'<span class="{cls}">{number:+.2f}%</span>'


def _pct_frac(value) -> str:
    """Fraction input (0.5 means 50.0%): evaluation success/pass rates."""
    number = _finite_float(value)
    if number is None:
        return "—"
    return f"{number:.1%}"


# Back-compat alias: the fraction form was the surviving definition.
_pct = _pct_frac  # alias, not a redefinition


def _badge(on: bool, on_text: str = "已启用",
           off_text: str = "未启用") -> str:
    cls = "badge-on" if on else "badge-off"
    return f'<span class="badge {cls}">{on_text if on else off_text}</span>'


# ------------------------------------------------------------------ data
def collect_paper_accounts(data_dir: Path) -> list[dict]:
    """Paper accounts from data/paper_trading/*.json; [] when none."""
    from xg_platform.paper_trading import PaperAccount

    accounts = []
    folder = data_dir / "paper_trading"
    if not folder.is_dir():
        return accounts
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            status = PaperAccount.from_dict(data).status()
            accounts.append({"name": path.stem, "status": status})
        except Exception as exc:  # corrupt file: degrade, never crash
            accounts.append({"name": path.stem,
                             "error": type(exc).__name__})
    return accounts


def collect_backtests(data_dir: Path) -> list[dict]:
    """Three-strategy comparison per candle file in data/candles/."""
    from xg_platform.candle_data import load_candles
    from xg_platform.strategies import compare_strategies

    results = []
    folder = data_dir / "candles"
    if not folder.is_dir():
        return results
    for path in sorted(folder.glob("*.json")):
        try:
            meta, candles = load_candles(path)
        except Exception as exc:
            results.append({"file": path.name,
                            "error": type(exc).__name__})
            continue
        entry = {"file": path.name, "meta": meta, "candles": candles}
        if len(candles) < MIN_CANDLES:
            entry["error"] = f"K 线不足 {MIN_CANDLES} 根（{len(candles)}）"
        else:
            symbol = meta.get("inst_id") or "BTC-USDT-SWAP"
            last = candles[-1].close
            qty = round(TARGET_NOTIONAL / last, 6) if last > 0 else 0.1
            entry["qty"] = qty
            entry["rows"] = compare_strategies(
                candles, symbol=symbol, qty=qty)
        results.append(entry)
    return results


def collect_strategy_lab_section(data_dir: Path) -> dict:
    """Latest persisted paper replay; missing/corrupt data degrades."""
    try:
        from xg_platform.strategy_lab import collect_replay
        return collect_replay(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "runs": [], "latest": None,
                "points": [], "error": type(exc).__name__}


def _ro_query(db_path: Path, query: str, params: tuple = ()):
    """Read-only sqlite query; None when DB/table missing or corrupt."""
    if not db_path.is_file():
        return None
    try:
        with closing(sqlite3.connect(
                Path(db_path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(query, params)]
    except sqlite3.Error:
        return None


def collect_agents(data_dir: Path,
                   registry_path: Path | None = None) -> dict:
    """Agent command section data; every source degrades gracefully."""
    from xg_platform.agent_chat import pending_approvals
    from xg_platform.registry import load_registry

    roles = []
    registry_error = None
    try:
        agents = load_registry(
            registry_path or ROOT / "config" / "agents.json")
        role_labels = {"commander": "总经理", "engineering": "研发工程",
                       "safety_supervisor": "审计员"}
        for agent in agents.values():
            note = ""
            if agent.id == "engineering" and not agent.enabled:
                note = "本地 CLI 会话只读启用（仅 project.read）"
            roles.append({
                "id": agent.id, "name": agent.name,
                "role": role_labels.get(agent.id, "专业智能体"),
                "mode": agent.mode, "enabled": agent.enabled,
                "permissions": list(agent.permissions), "note": note})
    except Exception as exc:  # corrupt registry: degrade, never crash
        registry_error = type(exc).__name__

    memory_rows = _ro_query(
        data_dir / "agent_memory.sqlite3",
        "SELECT COUNT(*) AS n FROM agent_memories")
    recent_memory = _ro_query(
        data_dir / "agent_memory.sqlite3",
        "SELECT content, created_at FROM agent_memories "
        "ORDER BY created_at DESC LIMIT 3") or []
    state_db = data_dir / "agent_state.sqlite3"
    tasks = _ro_query(
        state_db,
        "SELECT task_id, source, goal, routed_agent, tool_id, status, "
        "verdict, created_at FROM agent_tasks "
        "ORDER BY created_at DESC LIMIT 5")
    jobs = _ro_query(
        state_db,
        "SELECT job_id, name, schedule_type, interval_seconds, "
        "daily_time, enabled, next_run_at, last_status "
        "FROM scheduled_jobs ORDER BY next_run_at") or []
    alerts = _ro_query(
        state_db,
        "SELECT COUNT(*) AS n FROM scheduler_alerts "
        "WHERE acknowledged=0")
    approvals = pending_approvals(data_dir)
    return {
        "roles": roles,
        "registry_error": registry_error,
        "memory_count": memory_rows[0]["n"] if memory_rows else 0,
        "recent_memory": recent_memory,
        "recent_tasks": tasks or [],
        "tasks_available": tasks is not None,
        "pending_approvals": approvals["pending"],
        "approval_requests": approvals["requests"],
        "scheduled_jobs": jobs,
        "unacknowledged_alerts": alerts[0]["n"] if alerts else 0,
    }



def collect_goals(data_dir: Path) -> dict:
    """Goal section data; missing/corrupt DB degrades gracefully."""
    rows = _ro_query(
        data_dir / "agent_state.sqlite3",
        "SELECT goal_id, title, status, steps_used, max_steps, "
        "cost_used_usd, max_cost_usd, verdict, updated_at "
        "FROM agent_goals ORDER BY created_at DESC LIMIT 10")
    if rows is None:
        return {"goals": [], "available": False,
                "counts": {}}
    counts = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    return {"goals": rows, "available": True, "counts": counts}


def collect_skills(skills_dir: Path | None = None,
                   data_dir: Path | None = None) -> dict:
    """Skill packages + enable state; invalid packs degrade to note."""
    try:
        from xg_platform.skills import collect_skill_rows
        return collect_skill_rows(
            skills_dir, data_dir=Path(data_dir) if data_dir
            else ROOT / "data")
    except Exception as exc:  # invalid pack: show, never crash
        return {"skills": [], "enabled_count": 0,
                "error": type(exc).__name__}


def collect_plugins_section(data_dir: Path) -> dict:
    """Plugin manifests + enable state; invalid packs degrade to note."""
    try:
        from xg_platform.plugins import collect_plugins
        return collect_plugins(data_dir=data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"plugins": [], "enabled_count": 0,
                "error": type(exc).__name__}


def collect_knowledge(data_dir: Path) -> dict:
    """Knowledge base section data; missing/corrupt DB degrades."""
    try:
        from xg_platform.knowledge_base import knowledge_stats
        return knowledge_stats(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "count": 0, "recent": [],
                "fts_available": None, "error": type(exc).__name__}


def collect_evaluation(data_dir: Path) -> dict:
    """Self-improvement evaluation; missing/corrupt degrades."""
    try:
        from xg_platform.agent_improvement import collect_evaluation as _collect
        return _collect(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "error": type(exc).__name__,
                "tasks": {"total": 0, "completed": 0,
                          "success_rate": None},
                "audit": {"verdicts": 0, "pass": 0, "pass_rate": None},
                "goals": {"total": 0, "completed": 0, "avg_steps": None},
                "avg_steps": None, "skills": [],
                "skills_needing_optimization": [],
                "memory": {"total": 0, "accessed": 0, "recalls": 0,
                           "utilization_rate": None},
                "reviews": {"total": 0, "recent": []}}


def collect_health_section(data_dir: Path) -> dict:
    """Health score + alerts; missing/corrupt degrades gracefully."""
    try:
        from xg_platform.observability import collect_health
        return collect_health(ROOT, data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"score": None, "status": "unknown", "checks": [],
                "issues": [], "alerts": {"alerts": [],
                "unacknowledged": 0, "critical_unacknowledged": 0},
                "error": type(exc).__name__}


def collect_reports(data_dir: Path) -> dict:
    """Generated Markdown reports under data/reports/; degrades."""
    folder = data_dir / "reports"
    reports = []
    try:
        if folder.is_dir():
            for path in sorted(folder.glob("*.md"))[:20]:
                stat = path.stat()
                reports.append({
                    "name": path.name, "size_bytes": stat.st_size,
                    "modified": datetime.fromtimestamp(
                        stat.st_mtime).astimezone().strftime(
                            "%Y-%m-%d %H:%M:%S")})
    except OSError as exc:
        return {"reports": [], "error": type(exc).__name__}
    reports.sort(key=lambda r: r["modified"], reverse=True)
    return {"reports": reports}


def collect_backups_section(data_dir: Path) -> dict:
    """Backup zip summary; missing/corrupt degrades gracefully."""
    try:
        from xg_platform.data_backup import collect_backups
        return collect_backups(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"backups": [], "total": 0, "latest": None,
                "error": type(exc).__name__}


def collect_benchmark_section(data_dir: Path) -> dict:
    """Latest saved benchmark; missing/corrupt degrades gracefully."""
    try:
        from xg_platform.benchmark import collect_benchmark
        return collect_benchmark(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "results": [],
                "error": type(exc).__name__}


def collect_queue_section(data_dir: Path) -> dict:
    """Task queue summary; missing/corrupt degrades gracefully."""
    try:
        from xg_platform.task_queue import collect_queue
        return collect_queue(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "error": type(exc).__name__,
                "counts": {"queued": 0, "running": 0, "done": 0,
                           "failed": 0, "cancelled": 0, "total": 0},
                "tasks": []}


def collect_scheduler_section(data_dir: Path) -> dict:
    """Scheduler heartbeat summary; missing/corrupt degrades."""
    try:
        from xg_platform.scheduler_setup import (
            collect_scheduler_health)
        return collect_scheduler_health(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "status": "never",
                "last_tick_at": None, "next_expected_at": None,
                "age_seconds": None, "stale": False,
                "heartbeat_count": 0, "error": type(exc).__name__}


def collect_rules_section(data_dir: Path) -> dict:
    """Automation rules summary; missing/corrupt degrades gracefully."""
    try:
        from xg_platform.automation_rules import collect_rules
        return collect_rules(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "error": type(exc).__name__,
                "rules": [], "enabled_count": 0, "total": 0,
                "executions": []}


def collect_trends_section(data_dir: Path) -> dict:
    """Metric snapshot trends; missing/corrupt degrades gracefully."""
    try:
        from xg_platform.metrics_history import collect_trends
        return collect_trends(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "points": [], "count": 0,
                "latest": None, "error": type(exc).__name__}


def collect_visualization_section(data_dir: Path) -> dict:
    """任务/工具/活动/记忆图表聚合; missing/corrupt degrades."""
    try:
        from xg_platform.visualization import collect_visualization
        return collect_visualization(data_dir)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "days": 14, "daily_tasks": [],
                "success": None, "tool_distribution": None,
                "activity": None, "memory_growth": None,
                "error": type(exc).__name__}


def collect_topology_section(
        registry_path: Path | None = None) -> dict:
    """Agent role topology; corrupt registry degrades gracefully."""
    try:
        from xg_platform.metrics_history import collect_topology
        return collect_topology(ROOT, registry_path)
    except Exception as exc:  # never crash the dashboard
        return {"available": False, "nodes": [], "edges": [],
                "error": type(exc).__name__}


def collect_dashboard(data_dir: Path | None = None,
                      audit_db: str | None = None,
                      registry_path: Path | None = None) -> dict:
    data_dir = Path(data_dir) if data_dir else ROOT / "data"
    if audit_db is None:
        for name in ("tool_audit.sqlite3", "audit.sqlite3"):
            if (data_dir / name).exists():
                audit_db = str(data_dir / name)
                break
    health = collect_health_section(data_dir)
    evaluation = collect_evaluation(data_dir)
    # 历史指标快照：生成仪表盘时顺带落一条（60 秒节流，失败不影响）
    try:
        from xg_platform.metrics_history import (
            safe_record_metric_snapshot)
        safe_record_metric_snapshot(
            data_dir, source="dashboard", health=health,
            evaluation=evaluation, root=ROOT)
    except Exception:
        pass
    return {
        "health": health,
        "goals": collect_goals(data_dir),
        "knowledge": collect_knowledge(data_dir),
        "evaluation": evaluation,
        "trends": collect_trends_section(data_dir),
        "visualization": collect_visualization_section(data_dir),
        "topology": collect_topology_section(registry_path),
        "reports": collect_reports(data_dir),
        "backups": collect_backups_section(data_dir),
        "benchmark": collect_benchmark_section(data_dir),
        "skills": collect_skills(data_dir=data_dir),
        "plugins": collect_plugins_section(data_dir),
        "queue": collect_queue_section(data_dir),
        "rules": collect_rules_section(data_dir),
        "scheduler": collect_scheduler_section(data_dir),
        "generated_at": datetime.now().astimezone().strftime(
            "%Y-%m-%d %H:%M:%S %Z"),
        "status": collect_status(audit_db),
        "agents": collect_agents(data_dir, registry_path),
        "paper_accounts": collect_paper_accounts(data_dir),
        "backtests": collect_backtests(data_dir),
        "strategy_lab": collect_strategy_lab_section(data_dir),
    }


# ------------------------------------------------------------------- svg
def _sparkline(values, width=120, height=28):
    vals=[n for v in values if (n:=_finite_float(v)) is not None]
    if len(vals)<2: return ""
    lo,hi=min(vals),max(vals); span=(hi-lo) or 1.0
    pts=" ".join(f"{i*(width-4)/(len(vals)-1)+2:.1f},{2+(hi-v)/span*(height-4):.1f}" for i,v in enumerate(vals))
    color="#00ffa3" if vals[-1]>=vals[0] else "#ff4d6d"
    return (f'<svg class="spark" viewBox="0 0 {width} {height}" aria-hidden="true">'
            f'<polyline fill="none" stroke="{color}" stroke-opacity=".35" stroke-width="4" points="{pts}"/>'
            f'<polyline fill="none" stroke="{color}" stroke-width="1.6" points="{pts}"/></svg>')


def price_curve_svg(candles, width: int = 720, height: int = 200) -> str:
    """Inline SVG price curve: grid, gradient-look fill, glowing stroke."""
    closes = [n for c in candles
              if (n := _finite_float(getattr(c, "close", None)))
              is not None]
    if len(closes) < 2:
        return ""
    step = max(1, len(closes) // 240)
    points = closes[::step]
    if points[-1] != closes[-1]:
        points.append(closes[-1])
    lo, hi = min(points), max(points)
    span = (hi - lo) or 1.0
    pad, bottom = 8, 18
    coords = []
    for i, value in enumerate(points):
        x = pad + i * (width - 2 * pad) / (len(points) - 1)
        y = pad + (hi - value) / span * (height - pad - bottom)
        coords.append((x, y))
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    up = closes[-1] >= closes[0]
    color = "#00ffa3" if up else "#ff4d6d"
    grid = "".join(
        f'<line x1="{pad}" x2="{width-pad}" y1="{pad+i*(height-pad-bottom)/4:.1f}" '
        f'y2="{pad+i*(height-pad-bottom)/4:.1f}" class="gridline"/>'
        for i in range(5))
    area = (f"{pad},{height-bottom} " + pts +
            f" {width-pad},{height-bottom}")
    lx, ly = coords[-1]
    return (
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="价格曲线">{grid}'
        f'<polygon fill="{color}" fill-opacity=".14" points="{area}"/>'
        f'<polygon fill="{color}" fill-opacity=".06" points="{area}"/>'
        f'<polyline fill="none" stroke="{color}" stroke-opacity=".30" '
        f'stroke-width="5" points="{pts}"/>'
        f'<polyline fill="none" stroke="{color}" stroke-width="1.8" '
        f'points="{pts}"/>'
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="3.5" fill="{color}"/>'
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="8" fill="none" '
        f'stroke="{color}" stroke-opacity=".5"/>'
        f'<text x="{pad}" y="{height - 4}" class="svg-label">'
        f'首 {_num(closes[0])} · 末 {_num(closes[-1])} · '
        f'高 {_num(hi)} · 低 {_num(lo)}</text></svg>')


# ----------------------------------------------------------------- html
_CSS = """
:root{color-scheme:dark;--cyan:#00e5ff;--violet:#8b5cff;--green:#00ffa3;
--red:#ff4d6d;--amber:#ffb020;--ink:#d7f3ff;--dim:#7d93ad}
*{box-sizing:border-box}
body{margin:0;color:var(--ink);min-height:100vh;
 font-family:"Segoe UI",system-ui,"Microsoft YaHei",sans-serif;
 background:
  radial-gradient(900px 500px at 15% -10%,rgba(0,229,255,.20),transparent 60%),
  radial-gradient(900px 600px at 90% 0%,rgba(139,92,255,.22),transparent 60%),
  radial-gradient(700px 500px at 50% 115%,rgba(0,255,163,.10),transparent 60%),
  linear-gradient(180deg,#02040d,#040918 45%,#02040d)}
body::before{content:"";position:fixed;inset:0;pointer-events:none;opacity:.5;
 background:linear-gradient(rgba(0,229,255,.05) 1px,transparent 1px),
 linear-gradient(90deg,rgba(0,229,255,.05) 1px,transparent 1px);
 background-size:44px 44px;
 -webkit-mask-image:radial-gradient(ellipse at 50% 0%,#000 30%,transparent 85%);
 mask-image:radial-gradient(ellipse at 50% 0%,#000 30%,transparent 85%)}
main{position:relative;max-width:1100px;margin:0 auto;padding:22px 16px 48px}
header{display:flex;flex-wrap:wrap;gap:14px;align-items:center;
 justify-content:space-between;padding:18px 20px;margin-bottom:16px}
h1{font-size:clamp(20px,4vw,30px);margin:0;letter-spacing:.06em;
 background:linear-gradient(90deg,#fff,var(--cyan) 55%,var(--violet));
 -webkit-background-clip:text;background-clip:text;color:transparent;
 text-shadow:0 0 32px rgba(0,229,255,.25)}
.eyebrow{color:var(--cyan);font-size:11px;letter-spacing:.42em;margin-bottom:6px}
.sub{color:var(--dim);font-size:13px;margin-top:6px}
.clock{font-family:Consolas,"Courier New",monospace;font-size:clamp(20px,4vw,30px);
 color:var(--cyan);text-shadow:0 0 18px rgba(0,229,255,.8);text-align:right}
.clock small{display:block;font-size:11px;color:var(--dim);letter-spacing:.3em}
.lights{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
.light{display:inline-flex;align-items:center;gap:7px;font-size:12px;
 padding:5px 11px;border:1px solid rgba(0,229,255,.25);border-radius:999px;
 background:rgba(6,20,40,.55);color:var(--dim)}
.dot{width:8px;height:8px;border-radius:50%;background:#44566e}
.dot.on{background:var(--green);box-shadow:0 0 10px var(--green);
 animation:pulse 1.8s ease-in-out infinite}
.dot.warn{background:var(--amber);box-shadow:0 0 10px var(--amber);
 animation:pulse 2.6s ease-in-out infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.card{position:relative;margin-bottom:16px;padding:18px 20px;border-radius:14px;
 background:linear-gradient(160deg,rgba(16,34,64,.72),rgba(6,12,28,.78));
 border:1px solid rgba(0,229,255,.22);backdrop-filter:blur(10px);
 box-shadow:0 0 0 1px rgba(139,92,255,.08),0 18px 44px rgba(0,0,0,.5),
  inset 0 1px 0 rgba(255,255,255,.06)}
.card::before,.card::after{content:"";position:absolute;width:18px;height:18px;
 border:2px solid var(--cyan);opacity:.85}
.card::before{top:-2px;left:-2px;border-right:0;border-bottom:0;border-radius:14px 0 0 0}
.card::after{bottom:-2px;right:-2px;border-left:0;border-top:0;border-radius:0 0 14px 0}
h2{font-size:16px;margin:0 0 14px;letter-spacing:.18em;color:#fff}
h2::before{content:"▸ ";color:var(--cyan);text-shadow:0 0 10px var(--cyan)}
h3{font-size:14px;color:var(--cyan);letter-spacing:.08em;margin:16px 0 6px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));
 gap:12px;margin-bottom:16px}
.kpi{padding:16px 18px;border-radius:14px;position:relative;overflow:hidden;
 background:linear-gradient(160deg,rgba(0,229,255,.14),rgba(139,92,255,.10) 60%,rgba(6,12,28,.7));
 border:1px solid rgba(0,229,255,.35);
 box-shadow:0 0 24px rgba(0,229,255,.12),inset 0 1px 0 rgba(255,255,255,.08)}
.kpi .k{color:var(--dim);font-size:11px;letter-spacing:.28em}
.kpi .v{font-family:Consolas,"Courier New",monospace;
 font-size:clamp(24px,4vw,34px);margin:6px 0 2px;color:#fff;
 text-shadow:0 0 16px rgba(0,229,255,.75)}
.kpi .d{color:var(--dim);font-size:12px}
.spark{width:100%;height:28px;display:block;margin-top:6px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}
.kv{background:rgba(3,10,24,.6);border:1px solid rgba(0,229,255,.16);
 border-radius:10px;padding:11px 13px}
.kv .k{color:var(--dim);font-size:11px;letter-spacing:.22em}
.kv .v{font-size:15px;margin-top:4px;word-break:break-all}
.tablewrap{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:13px;
 font-family:Consolas,"Courier New",monospace}
th,td{padding:8px 9px;text-align:right;white-space:nowrap;
 border-bottom:1px solid rgba(0,229,255,.12)}
th:first-child,td:first-child{text-align:left}
th{color:var(--cyan);font-size:11px;letter-spacing:.18em;font-weight:600;
 border-bottom:1px solid rgba(0,229,255,.4)}
tbody tr:hover{background:rgba(0,229,255,.06)}
.pos{color:var(--green);text-shadow:0 0 10px rgba(0,255,163,.65)}
.neg{color:var(--red);text-shadow:0 0 10px rgba(255,77,109,.65)}
.badge{font-size:12px;padding:2px 10px;border-radius:999px;border:1px solid}
.badge-on{color:var(--green);border-color:rgba(0,255,163,.55);
 box-shadow:0 0 12px rgba(0,255,163,.25)}
.badge-off{color:var(--dim);border-color:rgba(125,147,173,.4)}
.empty{color:var(--dim);font-size:14px}
.note{color:var(--amber)}
svg.chart{width:100%;height:auto;display:block;margin-top:10px;
 background:rgba(2,8,20,.55);border:1px solid rgba(0,229,255,.18);
 border-radius:10px}
.gridline{stroke:rgba(0,229,255,.14);stroke-width:1}
.svg-label{fill:var(--dim);font-size:11px;font-family:Consolas,monospace}
code{color:#7df3ff;font-size:12px}
footer{color:var(--dim);font-size:12px;text-align:center;margin-top:26px;
 letter-spacing:.14em}
.topo-name{fill:#fff;font-size:13px;font-weight:600}
.topo-edge{stroke-dasharray:5 5;animation:dashflow 1.6s linear infinite}
@keyframes dashflow{to{stroke-dashoffset:-20}}
.halo{animation:halo 2.4s ease-in-out infinite;transform-origin:center;
 transform-box:fill-box}
@keyframes halo{0%,100%{opacity:.25;transform:scale(.92)}
 50%{opacity:.8;transform:scale(1.08)}}
.trend-line{stroke-dasharray:1400;stroke-dashoffset:1400;
 animation:drawline 1.8s ease-out forwards}
@keyframes drawline{to{stroke-dashoffset:0}}
.kpi{animation:rise .7s ease-out both}
.kpi:nth-child(2n){animation-delay:.06s}.kpi:nth-child(3n){animation-delay:.12s}
@keyframes rise{from{opacity:0;transform:translateY(10px)}
 to{opacity:1;transform:none}}
.viz-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));
 gap:6px 22px}
.viz-donut{display:flex;align-items:center;gap:18px;flex-wrap:wrap}
.viz-legend{font-size:13px;color:var(--dim);line-height:1.9}
@media(prefers-reduced-motion:reduce){*{animation:none!important}}
@media(max-width:640px){main{padding:14px 10px 36px}.card{padding:14px}
 header{padding:14px}.clock{text-align:left}}
"""


def _kv(label: str, value_html: str) -> str:
    return (f'<div class="kv"><div class="k">{_esc(label)}</div>'
            f'<div class="v">{value_html}</div></div>')


def _status_section(status: dict) -> str:
    tests, comp = status["tests"], status["components"]
    guardian = comp["guardian"]
    loop = comp["readonly_loop"]
    provider = comp["model_provider"]
    okx = comp["okx_readonly"]
    creds = okx["credential_env_present"]
    cards = [
        _kv("测试基线（静态计数）", f"{_count(tests['static_test_count'])} 例"),
        _kv("最近记录基线（Windows）",
            _esc(tests["last_recorded_windows_baseline"] or "无记录")),
        _kv("Guardian 模块", _badge(guardian["modules_present"],
                                    "齐全", "缺失")),
        _kv("生产 Listener", _badge(False, "", "未启动（需单独批准）")),
        _kv("SCM 服务", _badge(False, "", "未安装（需单独批准）")),
        _kv("只读闭环工具",
            "<code>" + "</code><br><code>".join(
                _esc(t) for t in loop["project_tools"]) + "</code>"),
        _kv("模型 provider",
            f"{_esc(provider['model'])}<br><code>"
            f"{_esc(provider['base_url'])}</code><br>"
            + _badge(provider["transport_enabled"],
                     "传输已启用", "传输未启用")
            + " Key 环境变量 "
            + _badge(provider["api_key_env_present"], "存在", "不存在")),
        _kv("OKX 只读骨架",
            _badge(okx["transport_enabled"], "传输已启用", "传输未启用")
            + f"<br>只读端点 {_len(okx['allowlisted_get_endpoints'])} 个"
            f" · 写端点代码层硬拒绝<br>凭据环境变量 "
            + _badge(all(creds.values()), "齐全", "未设置")),
        _kv("OKX 闭环工具（okx.query）",
            _badge(loop["okx_enabled_by_default"],
                   "默认启用", "默认未启用")),
        _kv("代码沙箱（code.run/test.run）",
            _badge(loop.get("sandbox_enabled_by_default", False),
                   "默认启用", "默认未启用")
            + "<br>AST allowlist · 隔离子进程 · 超时/输出上限"),
        _kv("运行环境", f"{_esc(status['os'])} · Python "
                        f"{_esc(status['python'])}"),
    ]
    return ('<section class="card"><h2>平台状态</h2><div class="grid">'
            + "".join(cards) + "</div></section>")


def _paper_section(accounts: list[dict]) -> str:
    head = '<section class="card"><h2>模拟账户（paper trading）</h2>'
    if not accounts:
        return (head + '<p class="empty">未启用：data/paper_trading/ '
                '下暂无模拟账户。启用 paper.trade 后在此显示权益、'
                '持仓与盈亏。</p></section>')
    blocks = []
    for account in accounts:
        if "error" in account:
            blocks.append(
                f'<p class="note">账户 {_esc(account["name"])} '
                f'读取失败（{_esc(account["error"])}），已跳过。</p>')
            continue
        s = account["status"]
        equity = _finite_float(s.get("equity"))
        initial = _finite_float(s.get("initial_cash"))
        pnl = (equity - initial) if equity is not None \
            and initial is not None else None
        cards = [
            _kv("账户", _esc(account["name"])),
            _kv("权益", _num(s["equity"])),
            _kv("初始资金", _num(s["initial_cash"])),
            _kv("总盈亏", _pct_points(pnl / initial * 100
                               if pnl is not None and initial else None)
                + f" ({_num(pnl)})"),
            _kv("已实现盈亏", _num(s["realized_pnl"])),
            _kv("手续费", _num(s["fees_paid"])),
            _kv("占用保证金", _num(s["used_margin"])),
            _kv("风控状态",
                ("熔断中 " if s["circuit_open"] else "正常 ")
                + _badge(s["kill_active"], "kill switch 已触发",
                         "kill switch 未触发")),
        ]
        block = '<div class="grid">' + "".join(cards) + "</div>"
        if s["positions"]:
            rows = "".join(
                "<tr>"
                f"<td>{_esc(p['symbol'])}</td><td>{_num(p['qty'], 6)}</td>"
                f"<td>{_num(p['avg_entry'])}</td>"
                f"<td>{_num(p['mark'])}</td>"
                f"<td>{_num(p['leverage'], 1)}x</td>"
                f"<td>{_num(p['unrealized_pnl'])}</td>"
                f"<td>{_num(p['liquidation_price'])}</td></tr>"
                for p in s["positions"])
            block += (
                "<div class=\"tablewrap\"><table><tr><th>持仓</th><th>数量</th><th>均价</th>"
                "<th>标记价</th><th>杠杆</th><th>未实现盈亏</th>"
                "<th>强平价估算</th></tr>" + rows + "</table></div>")
        else:
            block += '<p class="empty">当前无持仓。</p>'
        blocks.append(block)
    return head + "".join(blocks) + "</section>"


def _backtest_section(backtests: list[dict]) -> str:
    head = '<section class="card"><h2>策略回测对比（模拟）</h2>'
    if not backtests:
        return (head + '<p class="empty">暂无数据：data/candles/ 下没有 '
                'K 线文件。先运行 <code>py tools\\fetch_candles.py</code> '
                '拉取公开 K 线，再重新生成仪表盘。</p></section>')
    blocks = []
    for entry in backtests:
        if "error" in entry and "rows" not in entry:
            blocks.append(
                f'<p class="note">{_esc(entry["file"])}：'
                f'{_esc(entry["error"])}，已跳过。</p>')
            continue
        meta = entry["meta"]
        rows = "".join(
            "<tr>"
            f"<td>{_esc(r['strategy'])}</td>"
            f"<td>{_pct_points(r['total_return_pct'])}</td>"
            f"<td>{_num(r['max_drawdown_pct'])}"
            f"{'%' if _finite_float(r['max_drawdown_pct']) is not None else ''}</td>"
            f"<td>{_count(r['trades'])}</td><td>{_num(r['win_rate_pct'], 1)}"
            f"{'%' if _finite_float(r['win_rate_pct']) is not None else ''}</td>"
            f"<td>{_num(r['fees_paid'])}</td>"
            f"<td>{_count(r['risk_rejections'])}</td>"
            f"<td>{_num(r['final_equity'])}</td></tr>"
            for r in entry["rows"])
        blocks.append(
            f"<h3>{_esc(meta.get('inst_id') or entry['file'])} "
            f"{_esc(meta.get('bar') or '')} · {_len(entry['candles'])} 根"
            f" K 线 · 单笔数量 {_num(entry['qty'], 6)}"
            f"（名义约 {_num(TARGET_NOTIONAL, 0)}）</h3>"
            f'<p class="empty">来源 {_esc(meta.get("source"))} · '
            f'抓取于 {_esc(meta.get("fetched_at"))}</p>'
            "<div class=\"tablewrap\"><table><tr><th>策略</th><th>收益</th><th>最大回撤</th>"
            "<th>交易数</th><th>胜率</th><th>手续费</th><th>风控拒绝</th>"
            "<th>期末权益</th></tr>" + rows + "</table></div>"
            + price_curve_svg(entry["candles"]))
    return head + "".join(blocks) + "</section>"


def _equity_curve_svg(points: list[dict], width: int = 720,
                      height: int = 200) -> str:
    values = [n for p in points
              if (n := _finite_float(p.get("equity"))) is not None]
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    pad, bottom = 8, 18
    coords = []
    for i, value in enumerate(values):
        x = pad + i * (width - 2 * pad) / (len(values) - 1)
        y = pad + (hi - value) / span * (height - pad - bottom)
        coords.append(f"{x:.1f},{y:.1f}")
    color = "#00ffa3" if values[-1] >= values[0] else "#ff4d6d"
    return (
        f'<svg class="curve" viewBox="0 0 {width} {height}" '
        'role="img" aria-label="模拟回放权益曲线">'
        f'<polyline fill="none" stroke="{color}" stroke-opacity=".30" '
        f'stroke-width="5" points="{" ".join(coords)}"/>'
        f'<polyline fill="none" stroke="{color}" stroke-width="2" '
        f'points="{" ".join(coords)}"/></svg>')


def _strategy_lab_section(lab: dict) -> str:
    head = ('<section class="card"><h2>策略实验室与模拟回放 '
            'STRATEGY LAB</h2>')
    lab = lab or {}
    if lab.get("error"):
        return (head + '<p class="note">模拟回放数据读取失败'
                f'（{_esc(lab["error"])}），已跳过。</p></section>')
    latest = lab.get("latest") or {}
    if not lab.get("available") or not latest:
        return (head + '<p class="empty">暂无落表回放。运行 '
                '<code>py tools\\strategy_lab.py replay --sample '
                '--save</code> 逐根回放并保存持仓/权益曲线；'
                '<code>grid</code> 做参数网格与样本外验证。'
                '全部为模拟，非实盘、非投资建议。</p></section>')
    summary = latest.get("summary") or {}
    card = summary.get("scorecard") or {}
    risk = summary.get("risk_report") or {}
    suggestion = risk.get("position_suggestion") or {}
    streak = risk.get("losing_streak") or {}
    cards = [
        _kv("最近回放", f"{_esc(latest.get('strategy_name'))}<br>"
                        f"{_esc(latest.get('symbol'))} · "
                        f"{_count(latest.get('candles'))} 根 K 线<br>"
                        f"{_esc(str(latest.get('created_at') or '')[:19])}"),
        _kv("策略评分", f"{_num(card.get('score'))} / 100"
                        f"（{_esc(card.get('grade') or '-')}）<br>"
                        "相对比较分，非实盘许可"),
        _kv("收益 / 最大回撤",
            _pct_points(card.get("total_return_pct"))
            + f"<br>回撤 {_num(card.get('max_drawdown_pct'))}%"),
        _kv("夏普 / 胜率", f"{_num(card.get('sharpe'))} · "
                           f"{_num(card.get('win_rate_pct'), 1)}%<br>"
                           f"交易 {_count(card.get('trades'))} 笔"),
        _kv("换手 / 手续费", f"{_num(card.get('turnover_ratio'))}x<br>"
                             f"手续费 {_num(card.get('fees_paid'))}"),
        _kv("最长连亏", f"{_count(streak.get('max_consecutive_losses'))} 笔<br>"
                        f"{_num(streak.get('max_losing_streak_pnl'))}"),
        _kv("模拟仓位建议",
            f"qty {_num(suggestion.get('current_qty'), 6)} → "
            f"{_num(suggestion.get('suggested_qty'), 6)}<br>"
            "只降不升 · 非投资建议"),
        _kv("落表运行", f"{_len(lab.get('runs'))} 次最近记录<br>"
                        f"<code>{_esc(latest.get('run_id'))}</code>"),
    ]
    points = lab.get("points") or []
    rows = "".join(
        "<tr>"
        f"<td>{_count(p.get('idx'))}</td><td>{_count(p.get('ts'))}</td>"
        f"<td>{_num(p.get('close'))}</td><td>{_num(p.get('equity'))}</td>"
        f"<td>{_esc(p.get('position_side'))} "
        f"{_num(p.get('position_qty'), 6)}</td>"
        f"<td>{_num(p.get('unrealized_pnl'))}</td>"
        f"<td>{_num(p.get('drawdown_pct'))}%</td>"
        f"<td>{_esc(p.get('signal') or '-')}</td></tr>"
        for p in points[-12:])
    table = (
        '<div class="tablewrap"><table><tr><th>#</th><th>时间戳</th>'
        '<th>收盘</th><th>权益</th><th>持仓</th><th>未实现盈亏</th>'
        '<th>回撤</th><th>信号</th></tr>' + rows + '</table></div>'
    ) if rows else '<p class="empty">回放点为空。</p>'
    return (head
            + '<p class="empty">逐根 K 线纸面回放 · 持仓/权益点落 '
              '<code>data/paper_replay.sqlite3</code> · '
              '模拟结果，非实盘、非投资建议。</p>'
            + '<div class="grid">' + "".join(cards) + '</div>'
            + _equity_curve_svg(points) + table + '</section>')


def _agents_section(agents: dict) -> str:
    head = '<section class="card"><h2>智能体指挥区</h2>'
    if agents.get("registry_error"):
        return (head + f'<p class="note">智能体注册表读取失败'
                f'（{_esc(agents["registry_error"])}），已跳过。</p>'
                "</section>")
    role_cards = []
    for role in agents["roles"]:
        state = _badge(role["enabled"], "已启用", "配置未启用")
        note = f"<br>{_esc(role['note'])}" if role["note"] else ""
        role_cards.append(_kv(
            f"{role['role']} · {role['name']}（{role['id']}）",
            state + f" {_esc(role['mode'])}<br><code>"
            + "</code> <code>".join(
                _esc(p) for p in role["permissions"])
            + "</code>" + note))
    summary_cards = [
        _kv("记忆条数", f"{_count(agents['memory_count'])} 条"),
        _kv("待审批写请求", f"{_count(agents['pending_approvals'])} 条"
            + ("（决定用 tools/approvals.py）"
               if _finite_float(agents["pending_approvals"]) else "")),
        _kv("定时巡检", f"{_len(agents['scheduled_jobs'])} 个任务 · "
            f"未确认告警 {_count(agents['unacknowledged_alerts'])} 条"),
    ]
    block = ('<div class="grid">' + "".join(role_cards) + "</div>"
             '<div class="grid" style="margin-top:12px">'
             + "".join(summary_cards) + "</div>")
    if agents["approval_requests"]:
        rows = "".join(
            f"<tr><td>{_text(r['request_id'], 13)}…</td>"
            f"<td>{_esc(r['agent_id'])}</td><td>{_esc(r['path'])}</td>"
            f"<td>{_text(r['expires_at'], 19)}</td></tr>"
            for r in agents["approval_requests"])
        block += ('<h3>待审批</h3><div class="tablewrap"><table>'
                  "<tr><th>请求</th><th>智能体</th><th>目标</th>"
                  "<th>过期</th></tr>" + rows + "</table></div>")
    if agents["scheduled_jobs"]:
        rows = "".join(
            "<tr>"
            f"<td>{_esc(j['name'])}</td>"
            f"<td>{'每 ' + _count(j['interval_seconds']) + 's' if j['schedule_type'] == 'interval' else '每日 ' + _esc(j['daily_time'])}</td>"
            f"<td>{'启用' if j['enabled'] else '停用'}</td>"
            f"<td>{_text(j['next_run_at'], 19)}</td>"
            f"<td>{_esc(j['last_status'] or '未运行')}</td></tr>"
            for j in agents["scheduled_jobs"])
        block += ('<h3>定时巡检</h3><div class="tablewrap"><table>'
                  "<tr><th>任务</th><th>周期</th><th>状态</th>"
                  "<th>下次运行</th><th>上次结果</th></tr>"
                  + rows + "</table></div>")
    block += "<h3>最近任务</h3>"
    if agents["recent_tasks"]:
        rows = "".join(
            "<tr>"
            f"<td>{_text(t['created_at'], 19)}</td>"
            f"<td>{_esc(t['source'])}</td>"
            f"<td>{_text(t['goal'], 60)}</td>"
            f"<td>{_esc(t['routed_agent'] or '-')}</td>"
            f"<td>{_esc(t['tool_id'] or '-')}</td>"
            f"<td>{_esc(t['status'])}</td>"
            f"<td>{_esc(t['verdict'] or '-')}</td></tr>"
            for t in agents["recent_tasks"])
        block += ('<div class="tablewrap"><table><tr><th>时间</th>'
                  "<th>来源</th><th>目标</th><th>路由</th><th>工具</th>"
                  "<th>状态</th><th>审计</th></tr>"
                  + rows + "</table></div>")
    else:
        block += ('<p class="empty">暂无任务历史。用 '
                  '<code>py tools\agent_chat.py</code> 对话派单后，'
                  "最近任务在此显示。</p>")
    if agents["recent_memory"]:
        block += "<h3>最近记忆</h3>" + "".join(
            f'<p class="empty">[{_text(m["created_at"], 19)}] '
            f'{_text(m["content"], 160)}</p>'
            for m in agents["recent_memory"])
    return head + block + "</section>"



def _goals_section(goals_data: dict) -> str:
    head = '<section class="card"><h2>自主目标 GOALS</h2>'
    goals = (goals_data or {}).get("goals") or []
    if not goals:
        return (head + '<p class="empty">暂无目标。用 '
                '<code>py tools\\goals.py create</code> 创建，'
                '<code>run</code> 自主推进（步数/成本预算硬上限）。'
                '</p></section>')
    rows = "".join(
        "<tr>"
        f"<td>{_esc(g['title'])}<br><code>{_esc(g['goal_id'])}</code></td>"
        f"<td>{_esc(g['status'])}</td>"
        f"<td>{_count(g['steps_used'])}/{_count(g['max_steps'])}</td>"
        f"<td>{_esc(g['cost_used_usd'])}/{_esc(g['max_cost_usd'])} USD</td>"
        f"<td>{_esc(g['verdict'] or '-')}</td>"
        f"<td>{_text(g['updated_at'], 19)}</td></tr>"
        for g in goals)
    return (head + '<div class="tablewrap"><table><tr><th>目标</th>'
            "<th>状态</th><th>步数</th><th>模拟成本</th><th>验收</th>"
            "<th>更新</th></tr>" + rows + "</table></div></section>")


def _skills_section(skills_data: dict) -> str:
    head = '<section class="card"><h2>智能体技能 SKILLS</h2>'
    if skills_data.get("error"):
        return (head + '<p class="empty">技能包校验失败'
                f'（{_esc(skills_data["error"])}），'
                '用 tools/skills.py list 查看详情。</p></section>')
    skills = skills_data.get("skills") or []
    if not skills:
        return (head + '<p class="empty">暂无技能包'
                '（skills/ 目录为空）。</p></section>')
    rows = "".join(
        "<tr>"
        f"<td>{_esc(s['title'])}<br><code>{_esc(s['name'])}</code></td>"
        f"<td>{_esc(s.get('category') or '通用')}</td>"
        f"<td>v{_esc(s.get('version') or '1.0.0')}</td>"
        f"<td>{_esc(s.get('rating') if s.get('rating') is not None else '-')}</td>"
        f"<td>{'已启用' if s.get('enabled') else '未启用'}</td>"
        f"<td>{_esc(s['description'])}</td>"
        f"<td>{_esc('/'.join(s['triggers']))}</td>"
        f"<td>{_len(s['steps'])} 步</td></tr>"
        for s in skills)
    intro = ('<p class="empty">本地技能目录 skills/catalog.json'
             '（分类/版本/评分）；内置默认启用，'
             '<code>py tools\\skills.py install-local &lt;包&gt;</code> '
             '新装默认禁用，<code>enable</code> 显式启用后才执行。</p>')
    return (head + intro + '<div class="tablewrap"><table><tr><th>技能</th>'
            "<th>分类</th><th>版本</th><th>评分</th><th>状态</th>"
            "<th>描述</th><th>触发词</th><th>步骤</th></tr>"
            + rows + "</table></div></section>")


def _plugins_section(plugins_data: dict) -> str:
    head = '<section class="card"><h2>插件扩展 PLUGINS</h2>'
    plugins_data = plugins_data or {}
    intro = ('<p class="empty">插件清单 plugins/*.json 只声明只读工具'
             '（能力白名单+内置受信处理器），默认禁用，'
             '<code>py tools\\plugins.py enable &lt;名称&gt;</code> '
             '显式启用后才注册进闭环（票据+审计）。</p>')
    if plugins_data.get("error"):
        return (head + intro + '<p class="note">插件清单/状态校验失败'
                f'（{_esc(plugins_data["error"])}），全部未启用，'
                '用 tools/plugins.py list 查看详情。</p></section>')
    rows_data = plugins_data.get("plugins") or []
    if not rows_data:
        return (head + intro + '<p class="empty">暂无插件'
                '（plugins/ 目录为空）。</p></section>')
    def _row(p):
        deps = "/".join(d["name"] for d in p.get("dependencies") or []) \
            or "无"
        usage = p.get("usage_today") or {}
        return (
            "<tr>"
            f"<td>{_esc(p['title'])}<br><code>{_esc(p['name'])}"
            f" v{_esc(p['version'])}</code></td>"
            f"<td>{_esc(p.get('category', '通用'))}</td>"
            f"<td>{_esc(p.get('rating', 0))}</td>"
            f"<td>{_esc(p['description'])}</td>"
            f"<td>{_esc(' / '.join(t['tool_id'] for t in p['tools']))}</td>"
            f"<td>{_esc(deps)}</td>"
            f"<td>{_esc(usage.get('calls', 0))}</td>"
            f"<td>{'✅ 已启用' if p.get('enabled') else '⛔ 已禁用'}</td></tr>")
    rows = "".join(_row(p) for p in rows_data)
    return (head + intro + '<div class="tablewrap"><table><tr><th>插件</th>'
            "<th>分类</th><th>评分</th><th>描述</th><th>工具</th>"
            "<th>依赖</th><th>今日调用</th><th>状态</th></tr>"
            + rows + "</table></div></section>")


def _knowledge_section(knowledge: dict) -> str:
    head = '<section class="card"><h2>知识库 KNOWLEDGE</h2>'
    if knowledge.get("error"):
        return (head + '<p class="note">知识库读取失败'
                f'（{_esc(knowledge["error"])}）。</p></section>')
    if not knowledge.get("available"):
        return (head + '<p class="empty">知识库尚为空。用 '
                '<code>py tools\\knowledge.py add-file docs\\AGENT_RUNTIME.md</code> '
                '入库文档，或显式开启 web.fetch 抓取 allowlist 网页'
                '自动沉淀。</p></section>')
    fts = "FTS5 全文检索" if knowledge.get("fts_available") \
        else "LIKE 降级检索"
    rows = "".join(
        "<tr>"
        f"<td>{_esc(r['title'] or '（无标题）')}</td>"
        f"<td><code>{_esc(r['source'])}</code></td>"
        f"<td>{_esc(r['source_type'])}</td>"
        f"<td>{_esc(str(r['fetched_at'])[:19])}</td></tr>"
        for r in knowledge.get("recent") or [])
    return (head + f'<p class="empty">共 {_count(knowledge.get("count", 0))} 条'
            f' · {fts} · web.fetch 默认禁用（allowlist+SSRF 防护）'
            '，最近条目：</p>'
            '<div class="tablewrap"><table><tr><th>标题</th>'
            "<th>来源</th><th>类型</th><th>入库时间</th></tr>"
            + rows + "</table></div></section>")


def _evaluation_section(evaluation: dict) -> str:
    head = '<section class="card"><h2>自我改进评估 EVALUATION</h2>'
    evaluation = evaluation or {}
    if evaluation.get("error"):
        return (head + '<p class="note">评估数据读取失败'
                f'（{_esc(evaluation["error"])}）。</p></section>')
    if not evaluation.get("available"):
        return (head + '<p class="empty">暂无评估数据。运行复合任务/'
                '目标/技能后自动生成复盘，'
                '<code>py tools\\evaluate.py</code> 查看评估报告。'
                '</p></section>')
    tasks = evaluation.get("tasks") or {}
    audit = evaluation.get("audit") or {}
    memory = evaluation.get("memory") or {}
    reviews = evaluation.get("reviews") or {}
    avg = evaluation.get("avg_steps")
    block = (
        f'<p class="empty">任务成功率 {_pct_frac(tasks.get("success_rate"))}'
        f'（{_count(tasks.get("completed", 0))}/{_count(tasks.get("total", 0))}） · '
        f'审计通过率 {_pct_frac(audit.get("pass_rate"))}'
        f'（{_count(audit.get("pass", 0))}/{_count(audit.get("verdicts", 0))}） · '
        f'目标平均步数 {_num(avg, 1) if _finite_float(avg) is not None else "暂无数据"} · '
        f'记忆利用率 {_pct_frac(memory.get("utilization_rate"))}'
        f'（{_count(memory.get("accessed", 0))}/{_count(memory.get("total", 0))} 条，'
        f'共召回 {_count(memory.get("recalls", 0))} 次） · '
        f'复盘 {_count(reviews.get("total", 0))} 条</p>')
    skills = evaluation.get("skills") or []
    if skills:
        rows = "".join(
            "<tr>"
            f"<td><code>{_esc(s['skill'])}</code></td>"
            f"<td>{_count(s['successes'])}/{_count(s['runs'])}</td>"
            f"<td>{_pct_frac(s.get('success_rate'))}</td>"
            f"<td>{'⚠ 待优化' if s.get('needs_optimization') else '正常'}"
            "</td></tr>"
            for s in skills)
        block += ('<div class="tablewrap"><table><tr><th>技能</th>'
                  "<th>成功/运行</th><th>成功率</th><th>状态</th></tr>"
                  + rows + "</table></div>")
    recent = reviews.get("recent") or []
    if recent:
        block += "<h3>最近复盘</h3>" + "".join(
            f'<p class="empty">[{_esc(r["kind"])}/'
            f'{_esc(r["category"])}] {_esc(r["status"])} '
            f'{_esc((r["summary"] or "")[:140])}</p>'
            for r in recent[:5])
    return head + block + "</section>"


def _reports_section(reports_data: dict) -> str:
    head = '<section class="card"><h2>文档与报告 DOCUMENTS</h2>'
    reports_data = reports_data or {}
    if reports_data.get("error"):
        return (head + '<p class="note">报告目录读取失败'
                f'（{_esc(reports_data["error"])}）。</p></section>')
    reports = reports_data.get("reports") or []
    intro = ('<p class="empty">doc.parse 解析 Markdown/CSV/JSON/日志 · '
             'data.analyze 分析 CSV 数值列 · 报告经写审批门生成'
             '（<code>py tools\\documents.py report</code>）。</p>')
    if not reports:
        return (head + intro + '<p class="empty">暂无生成报告'
                '（data/reports/ 为空）。</p></section>')
    rows = "".join(
        f"<tr><td><code>{_esc(r['name'])}</code></td>"
        f"<td>{_count(r['size_bytes'])}</td><td>{_esc(r['modified'])}</td></tr>"
        for r in reports)
    return (head + intro + '<div class="tablewrap"><table>'
            "<tr><th>报告</th><th>字节</th><th>生成时间</th></tr>"
            + rows + "</table></div></section>")


def _backups_section(backups_data: dict) -> str:
    head = '<section class="card"><h2>备份与恢复 BACKUP</h2>'
    backups_data = backups_data or {}
    if backups_data.get("error"):
        return (head + '<p class="note">备份目录读取失败'
                f'（{_esc(backups_data["error"])}）。</p></section>')
    backups = backups_data.get("backups") or []
    intro = ('<p class="empty">一键备份 data 关键库+config+skills'
             '（排除密钥，清单哈希校验，轮转保留）· '
             '<code>py tools\\backup.py create</code> · '
             '恢复演练 <code>drill</code> 不碰现网 · '
             '清理 <code>cleanup</code> 默认 dry-run。</p>')
    if not backups:
        return (head + intro + '<p class="empty">备份库尚无 zip'
                '（data/backups/ 为空）。</p></section>')
    rows = "".join(
        f"<tr><td><code>{_esc(b['name'])}</code></td>"
        f"<td>{_count(b['size_bytes'])}</td><td>{_esc(b['modified'])}</td></tr>"
        for b in backups)
    return (head + intro + '<div class="tablewrap"><table>'
            "<tr><th>备份文件</th><th>字节</th><th>生成时间</th></tr>"
            + rows + "</table></div></section>")


def _benchmark_section(benchmark_data: dict) -> str:
    head = '<section class="card"><h2>性能基准 BENCHMARK</h2>'
    benchmark_data = benchmark_data or {}
    if benchmark_data.get("error"):
        return (head + '<p class="note">基准结果读取失败'
                f'（{_esc(benchmark_data["error"])}）。</p></section>')
    intro = ('<p class="empty">隔离数据测量（不污染现网）· '
             '<code>py tools\\benchmark.py --save</code> 更新 · '
             '任务执行含只读子进程启动开销。</p>')
    results = benchmark_data.get("results") or []
    if not benchmark_data.get("available") or not results:
        return (head + intro + '<p class="empty">尚无基准结果'
                '（data/benchmark.json 不存在）。</p></section>')
    rows = "".join(
        f"<tr><td>{_esc(r.get('label'))}</td>"
        f"<td>{_count(r.get('iterations'))}</td>"
        f"<td>{_num(r.get('p50_ms'), 3)}</td><td>{_num(r.get('p95_ms'), 3)}</td>"
        f"<td>{_num(r.get('max_ms'), 3)}</td>"
        f"<td>{_num(r.get('ops_per_sec'), 1)}</td>"
        f"<td>{_count(r.get('errors', 0))}</td></tr>" for r in results)
    return (head + intro
            + f'<p class="empty">生成时间 '
              f'{_esc(benchmark_data.get("generated_at"))}</p>'
            + '<div class="tablewrap"><table>'
              "<tr><th>模块</th><th>次数</th><th>p50 ms</th>"
              "<th>p95 ms</th><th>max ms</th><th>ops/s</th>"
              "<th>错误</th></tr>" + rows + "</table></div></section>")


def _queue_section(queue_data: dict) -> str:
    head = '<section class="card"><h2>任务队列 QUEUE</h2>'
    queue_data = queue_data or {}
    if queue_data.get("error"):
        return (head + '<p class="note">任务队列读取失败'
                f'（{_esc(queue_data["error"])}）。</p></section>')
    counts = queue_data.get("counts") or {}
    intro = ('<p class="empty">入队排队、单步 tick 消费（不常驻）· '
             f"queued {_count(counts.get('queued', 0))} · "
             f"running {_count(counts.get('running', 0))} · "
             f"done {_count(counts.get('done', 0))} · "
             f"failed {_count(counts.get('failed', 0))} · "
             f"cancelled {_count(counts.get('cancelled', 0))} · "
             '<code>py tools\\queue.py submit &lt;任务&gt;</code> 入队 · '
             '<code>tick</code> 执行一个 · 失败进告警中心。</p>')
    tasks = queue_data.get("tasks") or []
    if not tasks:
        return (head + intro + '<p class="empty">队列尚无任务'
                '（/queue submit 入队）。</p></section>')
    rows = "".join(
        f"<tr><td><code>{_esc(t.get('queue_id'))}</code></td>"
        f"<td>{_esc(t.get('status'))}</td>"
        f"<td>{_esc(t.get('priority'))}</td>"
        f"<td>{_esc(str(t.get('title') or '')[:80])}</td>"
        f"<td>{_esc(t.get('result_status') or '-')}</td>"
        f"<td>{_esc(str(t.get('created_at') or '')[:19])}</td></tr>"
        for t in tasks)
    return (head + intro + '<div class="tablewrap"><table>'
            "<tr><th>队列 ID</th><th>状态</th><th>优先级</th>"
            "<th>任务</th><th>结果</th><th>入队时间</th></tr>"
            + rows + "</table></div></section>")


def _scheduler_section(sched: dict) -> str:
    head = '<section class="card"><h2>调度健康 SCHEDULER</h2>'
    sched = sched or {}
    if sched.get("error"):
        return (head + '<p class="note">调度心跳读取失败'
                f'（{_esc(sched["error"])}）。</p></section>')
    if sched.get("status") == "never" or not sched.get("last_tick_at"):
        return (head + '<p class="empty">从未 tick（自动调度未挂载，'
                '可选）。生成挂载脚本：'
                '<code>py tools\\scheduler_setup.py scripts</code>，'
                '审阅后自己运行 '
                '<code>data\\install_scheduler_task.ps1</code>，'
                '每 5 分钟 tick 一次；卸载脚本同目录生成。'
                '</p></section>')
    age = sched.get("age_seconds")
    age_text = f"{int(age) // 60} 分钟前" if isinstance(age, int) \
        else "-"
    state = "⚠ 已停滞" if sched.get("stale") else "✅ 正常"
    rows = (
        f"<tr><td>状态</td><td>{state}</td></tr>"
        f"<tr><td>上次 tick</td><td>"
        f"{_esc(str(sched.get('last_tick_at') or '-')[:19])}"
        f"（{_esc(age_text)}）</td></tr>"
        f"<tr><td>下次预计</td><td>"
        f"{_esc(str(sched.get('next_expected_at') or '-')[:19])}"
        "</td></tr>"
        f"<tr><td>来源 / 结果</td><td>"
        f"{_esc(sched.get('last_source') or '-')} / "
        f"{_esc(sched.get('last_status') or '-')}</td></tr>"
        f"<tr><td>详情</td><td>"
        f"{_esc(str(sched.get('last_detail') or '')[:160])}</td></tr>"
        f"<tr><td>心跳总数</td><td>"
        f"{_count(sched.get('heartbeat_count', 0))}</td></tr>")
    intro = ('<p class="empty">计划任务周期 tick 心跳 · '
             '长时间未 tick 进告警中心 · '
             '<code>py tools\\scheduler_setup.py status</code> 查看 · '
             '<code>check-stale</code> 停滞告警。</p>')
    return (head + intro + '<div class="tablewrap"><table>'
            + rows + "</table></div></section>")


def _rules_section(rules_data: dict) -> str:
    head = '<section class="card"><h2>自动化规则 RULES</h2>'
    rules_data = rules_data or {}
    if rules_data.get("error"):
        return (head + '<p class="note">自动化规则读取失败'
                f'（{_esc(rules_data["error"])}）。</p></section>')
    intro = ('<p class="empty">事件驱动 IFTTT 式自动化（默认无规则'
             '不自动执行）· 动作白名单只读/受控不绕审批门 · '
             '冷却+每日上限防风暴 · '
             '<code>py tools\\rules.py add|list|tick</code> 管理 · '
             f"启用 {_count(rules_data.get('enabled_count', 0))}/"
             f"{_count(rules_data.get('total', 0))} 条。</p>")
    rules = rules_data.get("rules") or []
    if not rules:
        return (head + intro + '<p class="empty">尚无自动化规则'
                '（tools/rules.py add 添加）。</p></section>')
    rows = "".join(
        f"<tr><td>{_esc(r.get('name'))}</td>"
        f"<td>{'已启用' if r.get('enabled') else '已禁用'}</td>"
        f"<td>{_esc(r.get('event_type'))}</td>"
        f"<td>{_esc(r.get('action_type'))}</td>"
        f"<td>{_count(r.get('trigger_count', 0))}</td>"
        f"<td>{_esc(str(r.get('last_triggered_at') or '-')[:19])}</td></tr>"
        for r in rules)
    executions = rules_data.get("executions") or []
    exec_rows = "".join(
        f"<tr><td>{_esc(str(e.get('at') or '')[:19])}</td>"
        f"<td>{_esc(e.get('status'))}</td>"
        f"<td>{_esc(str(e.get('detail') or '')[:160])}</td></tr>"
        for e in executions[:5])
    exec_html = (
        '<div class="tablewrap"><table><tr><th>最近执行</th>'
        "<th>状态</th><th>详情</th></tr>" + exec_rows
        + "</table></div>") if exec_rows else ""
    return (head + intro + '<div class="tablewrap"><table>'
            "<tr><th>规则</th><th>状态</th><th>当（事件）</th>"
            "<th>则（动作）</th><th>已触发</th><th>上次触发</th></tr>"
            + rows + "</table></div>" + exec_html + "</section>")


def trend_chart_svg(points: list, width: int = 720,
                    height: int = 210) -> str:
    """健康分/成功率/审计通过率趋势（统一 0-100 轴，纯 SVG）。"""
    series = [
        ("健康分", "#00e5ff",
         [_finite_float(p.get("health_score")) for p in points]),
        ("任务成功率%", "#00ffa3",
         [None if _finite_float(p.get("task_success_rate")) is None
          else _finite_float(p.get("task_success_rate")) * 100
          for p in points]),
        ("审计通过率%", "#8b5cff",
         [None if _finite_float(p.get("audit_pass_rate")) is None
          else _finite_float(p.get("audit_pass_rate")) * 100
          for p in points]),
    ]
    series = [(label, color, vals) for label, color, vals in series
              if sum(v is not None for v in vals) >= 1]
    if not points or not series:
        return ""
    pad, bottom, top = 34, 22, 12
    n = len(points)

    def xy(i, v):
        x = pad + (width - pad - 14) * (i / (n - 1) if n > 1 else 0.5)
        y = top + (100 - min(100, max(0, v))) / 100 * (
            height - top - bottom)
        return x, y

    grid = "".join(
        f'<line x1="{pad}" x2="{width-14}" '
        f'y1="{top + i*(height-top-bottom)/4:.1f}" '
        f'y2="{top + i*(height-top-bottom)/4:.1f}" class="gridline"/>'
        f'<text x="4" y="{top + i*(height-top-bottom)/4 + 4:.1f}" '
        f'class="svg-label">{100 - i*25}</text>'
        for i in range(5))
    paths = []
    legend = []
    for idx, (label, color, vals) in enumerate(series):
        coords = [xy(i, v) for i, v in enumerate(vals) if v is not None]
        if len(coords) >= 2:
            pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
            paths.append(
                f'<polyline fill="none" stroke="{color}" '
                f'stroke-opacity=".28" stroke-width="5" points="{pts}"/>'
                f'<polyline class="trend-line" fill="none" '
                f'stroke="{color}" stroke-width="2" points="{pts}"/>')
        lx, ly = coords[-1]
        last = [v for v in vals if v is not None][-1]
        paths.append(
            f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="3.5" '
            f'fill="{color}"><title>{_esc(label)} '
            f'{last:.1f}</title></circle>'
            f'<circle class="halo" cx="{lx:.1f}" cy="{ly:.1f}" r="8" '
            f'fill="none" stroke="{color}" stroke-opacity=".55"/>')
        legend.append(
            f'<text x="{pad + idx*170}" y="{height-5}" '
            f'class="svg-label" fill="{color}">■ {_esc(label)} '
            f'{last:.1f}</text>')
    first = _text(str(points[0].get("captured_at") or "")[:16])
    last_t = _text(str(points[-1].get("captured_at") or "")[:16])
    return (
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="指标趋势图">{grid}{"".join(paths)}'
        f'{"".join(legend)}'
        f'<text x="{width-14}" y="{height-5}" text-anchor="end" '
        f'class="svg-label">{first} → {last_t}</text></svg>')


def topology_svg(topology: dict, width: int = 720,
                 height: int = 340) -> str:
    """智能体角色拓扑：总经理居中、专业环绕、审计员独立复核。"""
    import math as _math
    nodes = [n for n in (topology or {}).get("nodes") or []
             if isinstance(n, dict) and n.get("id")]
    if not nodes:
        return ""
    cx, cy = width / 2, height / 2
    commander = next((n for n in nodes if n.get("kind") == "commander"),
                     None)
    auditor = next((n for n in nodes if n.get("kind") == "auditor"),
                   None)
    specialists = [n for n in nodes
                   if n.get("kind") not in ("commander", "auditor")]
    pos: dict[str, tuple[float, float]] = {}
    if commander:
        pos[commander["id"]] = (cx, cy)
    if auditor:
        pos[auditor["id"]] = (cx, 44)
    ring = specialists or [n for n in nodes
                           if n["id"] not in pos]
    for i, node in enumerate(ring):
        angle = (2 * _math.pi * i / max(1, len(ring))) - _math.pi / 2 + _math.pi / max(1, len(ring))
        # 避开顶部审计员位置：环半径横向拉开
        pos[node["id"]] = (cx + 300 * _math.cos(angle),
                           cy + 118 * _math.sin(angle) + 18)
    for node in nodes:  # 无总经理时其余节点补位
        pos.setdefault(node["id"], (cx, cy))
    edge_svg = []
    for edge in (topology or {}).get("edges") or []:
        if not isinstance(edge, dict):
            continue
        a, b = pos.get(edge.get("from")), pos.get(edge.get("to"))
        if not a or not b:
            continue
        label = str(edge.get("label") or "")
        color = "#8b5cff" if label in ("复核", "送审", "裁决") \
            else "#00e5ff"
        mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
        edge_svg.append(
            f'<line class="topo-edge" x1="{a[0]:.1f}" y1="{a[1]:.1f}" '
            f'x2="{b[0]:.1f}" y2="{b[1]:.1f}" stroke="{color}" '
            f'stroke-opacity=".45" stroke-width="1.4"/>'
            f'<text x="{mx:.1f}" y="{my-4:.1f}" text-anchor="middle" '
            f'class="svg-label">{_esc(label)}</text>')
    node_svg = []
    for node in nodes:
        x, y = pos[node["id"]]
        kind = node.get("kind")
        color = ("#00e5ff" if kind == "commander" else
                 "#8b5cff" if kind == "auditor" else "#00ffa3")
        r = 34 if kind in ("commander", "auditor") else 27
        enabled = bool(node.get("enabled"))
        opacity = "1" if enabled else ".45"
        node_svg.append(
            f'<g opacity="{opacity}">'
            f'<circle class="halo" cx="{x:.1f}" cy="{y:.1f}" '
            f'r="{r+7}" fill="none" stroke="{color}" '
            f'stroke-opacity=".35"/>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{r}" '
            f'fill="rgba(6,16,34,.92)" stroke="{color}" '
            f'stroke-width="1.8"/>'
            f'<text x="{x:.1f}" y="{y-2:.1f}" text-anchor="middle" '
            f'class="topo-name">{_esc(node.get("name"))}</text>'
            f'<text x="{x:.1f}" y="{y+13:.1f}" text-anchor="middle" '
            f'class="svg-label">{_esc(node.get("role"))}'
            f'{" · 启用" if enabled else " · 待启用"}</text></g>')
    return (
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="智能体拓扑图">{"".join(edge_svg)}'
        f'{"".join(node_svg)}</svg>')


def _trends_section(trends: dict) -> str:
    head = '<section class="card"><h2>指标趋势 TRENDS</h2>'
    trends = trends or {}
    points = trends.get("points") or []
    if trends.get("error"):
        return (head + '<p class="note">趋势数据读取失败'
                f'（{_esc(trends["error"])}）。</p></section>')
    if not points:
        return (head + '<p class="empty">暂无历史指标快照。运行 '
                '<code>py tools\\health.py</code> 或 '
                '<code>py tools\\evaluate.py</code> 后自动落表，'
                '趋势图随积累显现。</p></section>')
    latest = trends.get("latest") or points[-1]
    return (head
            + f'<p class="empty">历史快照 {_count(trends.get("count"))} '
              f'条（展示最近 {_len(points)} 条）· 最近采集 '
              f'{_text(str(latest.get("captured_at") or "")[:19])}'
              f'（{_esc(latest.get("source"))}）· health/evaluate/'
              '仪表盘生成时节流落表</p>'
            + trend_chart_svg(points) + "</section>")


def _viz_count(value) -> int:
    number = _finite_float(value)
    if number is None:
        return 0
    return max(0, min(int(number), 10 ** 9))


def _viz_rows(value, limit: int) -> list[dict]:
    """渲染直调有界：列表截断 + 非 dict 条目容错跳过。"""
    if not isinstance(value, (list, tuple)):
        return []
    return [e for e in value[:limit] if isinstance(e, dict)]


def _viz_width(width, default: int = 720) -> int:
    number = _finite_float(width)
    if number is None:
        return default
    return max(320, min(int(number), 2000))


def daily_bar_svg(daily: list, width: int = 720,
                  height: int = 200) -> str:
    """按日完成量柱状（完成绿 + 其他琥珀堆叠，纯 SVG）。"""
    daily = _viz_rows(daily, 90)
    if not daily:
        return ""
    width = _viz_width(width)
    height = max(80, min(_viz_count(height) or 200, 600))
    pad, bottom, top = 34, 30, 16
    peak = max([_viz_count(d.get("total")) for d in daily] + [1])
    slot = (width - pad - 14) / len(daily)
    bar_w = max(4.0, slot * 0.62)
    parts = []
    for i in range(5):
        y = top + i * (height - top - bottom) / 4
        parts.append(
            f'<line x1="{pad}" x2="{width-14}" y1="{y:.1f}" y2="{y:.1f}" '
            f'class="gridline"/><text x="4" y="{y+4:.1f}" '
            f'class="svg-label">{peak * (4 - i) / 4:.0f}</text>')
    for i, entry in enumerate(daily):
        completed = min(_viz_count(entry.get("total")),
                        _viz_count(entry.get("completed")))
        other = _viz_count(entry.get("total")) - completed
        x = pad + i * slot + (slot - bar_w) / 2
        base = height - bottom
        scale = (height - top - bottom) / peak
        done_h, other_h = completed * scale, max(0, other) * scale
        date = _esc(str(entry.get("date") or "")[5:])
        parts.append(
            f'<rect x="{x:.1f}" y="{base-done_h:.1f}" width="{bar_w:.1f}" '
            f'height="{done_h:.1f}" fill="#00ffa3" fill-opacity=".85">'
            f'<title>{date} 完成 {completed}</title></rect>')
        if other_h > 0:
            parts.append(
                f'<rect x="{x:.1f}" y="{base-done_h-other_h:.1f}" '
                f'width="{bar_w:.1f}" height="{other_h:.1f}" '
                f'fill="#ffb020" fill-opacity=".85">'
                f'<title>{date} 其他 {max(0, other)}</title></rect>')
        if i % 2 == 0 or i == len(daily) - 1:
            parts.append(
                f'<text x="{x+bar_w/2:.1f}" y="{height-12}" '
                f'text-anchor="middle" class="svg-label">{date}</text>')
    parts.append(
        f'<text x="{pad}" y="{height-1}" class="svg-label" '
        f'fill="#00ffa3">■ 已完成</text>'
        f'<text x="{pad+76}" y="{height-1}" class="svg-label" '
        f'fill="#ffb020">■ 其他状态</text>')
    return (f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="按日完成量柱状图">{"".join(parts)}</svg>')


def success_donut_svg(success: dict, size: int = 170) -> str:
    """成功率环形图（纯 SVG stroke-dasharray）。"""
    success = success if isinstance(success, dict) else {}
    rate = _finite_float(success.get("rate"))
    if rate is None:
        return '<p class="empty">暂无任务记录，成功率待积累。</p>'
    rate = min(1.0, max(0.0, rate))
    size = max(80, min(_viz_count(size) or 170, 400))
    radius, stroke = 66, 18
    circ = 2 * 3.141592653589793 * radius
    center = size / 2
    return (
        f'<div class="viz-donut"><svg width="{size}" height="{size}" '
        f'viewBox="0 0 {size} {size}" role="img" aria-label="成功率环形图">'
        f'<circle cx="{center}" cy="{center}" r="{radius}" fill="none" '
        f'stroke="rgba(255,176,32,.28)" stroke-width="{stroke}"/>'
        f'<circle cx="{center}" cy="{center}" r="{radius}" fill="none" '
        f'stroke="#00ffa3" stroke-width="{stroke}" stroke-linecap="round" '
        f'stroke-dasharray="{circ*rate:.1f} {circ:.1f}" '
        f'transform="rotate(-90 {center} {center})"/>'
        f'<text x="{center}" y="{center+2}" text-anchor="middle" '
        f'fill="#fff" font-size="30" font-weight="700">'
        f'{rate*100:.0f}%</text>'
        f'<text x="{center}" y="{center+24}" text-anchor="middle" '
        f'class="svg-label">成功率</text></svg>'
        f'<div class="viz-legend">'
        f'■ <span class="pos">已完成 '
        f'{_count(success.get("completed"))}</span><br>'
        f'■ <span class="neg">失败 '
        f'{_count(success.get("failed"))}</span><br>'
        f'■ 其他 {_count(success.get("other"))}<br>'
        f'共 {_count(success.get("total"))} 个任务（全部历史）</div></div>')


def tool_bars_svg(distribution: dict, width: int = 720) -> str:
    """工具调用分布横向条（纯 SVG，标签转义）。"""
    tools = _viz_rows(
        (distribution or {}).get("tools")
        if isinstance(distribution, dict) else None, 16)
    width = _viz_width(width)
    if not tools:
        return '<p class="empty">暂无工具调用记录。</p>'
    row_h, label_w = 26, 210
    height = row_h * len(tools) + 8
    peak = max([_viz_count(t.get("count")) for t in tools] + [1])
    colors = ["#00e5ff", "#8b5cff", "#00ffa3", "#ffb020",
              "#ff4d6d", "#4da3ff", "#c792ff", "#7df3ff", "#7d93ad"]
    parts = []
    for i, tool in enumerate(tools):
        count = _viz_count(tool.get("count"))
        share = max(0.0, min(1.0,
                             _finite_float(tool.get("share")) or 0.0))
        y = 6 + i * row_h
        bar_w = (width - label_w - 110) * count / peak
        color = colors[i % len(colors)]
        parts.append(
            f'<text x="4" y="{y+14}" class="svg-label">'
            f'{_esc(str(tool.get("tool_id") or "")[:30])}</text>'
            f'<rect x="{label_w}" y="{y+3}" width="{max(2.0, bar_w):.1f}" '
            f'height="13" rx="3" fill="{color}" fill-opacity=".85">'
            f'<title>{_esc(str(tool.get("tool_id") or "")[:80])} '
            f'{count} 次</title></rect>'
            f'<text x="{label_w+bar_w+8:.1f}" y="{y+14}" '
            f'class="svg-label">{count} · {share*100:.0f}%</text>')
    return (f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="工具调用分布">{"".join(parts)}</svg>')


def activity_heatmap_svg(activity: dict, width: int = 720) -> str:
    """近 7 天 × 24 小时活动热力（任务+工具调用，纯 SVG）。"""
    activity = activity if isinstance(activity, dict) else {}
    grid = activity.get("grid") or []
    grid = [row[:24] if isinstance(row, (list, tuple)) else []
            for row in grid[:31]] if isinstance(grid, (list, tuple)) \
        else []
    dates = activity.get("dates") or []
    dates = dates[:31] if isinstance(dates, (list, tuple)) else []
    width = _viz_width(width)
    if not grid:
        return '<p class="empty">暂无活动记录。</p>'
    label_w, top, cell_h = 64, 20, 22
    cell_w = (width - label_w - 10) / 24
    height = top + cell_h * len(grid) + 18
    peak = max([_viz_count(v) for row in grid for v in row] + [1])
    parts = []
    for hour in (0, 6, 12, 18, 23):
        parts.append(
            f'<text x="{label_w+hour*cell_w+cell_w/2:.1f}" y="13" '
            f'text-anchor="middle" class="svg-label">{hour}时</text>')
    for r, row in enumerate(grid):
        date = _esc(str(dates[r] if r < len(dates) else "")[5:])
        y = top + r * cell_h
        parts.append(
            f'<text x="4" y="{y+15}" class="svg-label">{date}</text>')
        for hour in range(24):
            value = _viz_count(row[hour]) if hour < len(row) else 0
            opacity = 0.07 + 0.93 * value / peak if value else 0.07
            parts.append(
                f'<rect x="{label_w+hour*cell_w+1:.1f}" y="{y+1}" '
                f'width="{cell_w-2:.1f}" height="{cell_h-2}" rx="3" '
                f'fill="#00e5ff" fill-opacity="{opacity:.2f}">'
                f'<title>{date} {hour}时 活动 {value}</title></rect>')
    return (f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="智能体活动热力图">{"".join(parts)}</svg>')


def memory_growth_svg(memory: dict, width: int = 720,
                      height: int = 190) -> str:
    """记忆增长曲线（累计条数面积图，纯 SVG）。"""
    points = _viz_rows(
        (memory or {}).get("points")
        if isinstance(memory, dict) else None, 366)
    width = _viz_width(width)
    height = max(80, min(_viz_count(height) or 190, 600))
    if not points:
        return '<p class="empty">暂无长期记忆数据。</p>'
    pad, bottom, top = 40, 26, 14
    values = [_viz_count(p.get("cumulative")) for p in points]
    peak = max(values + [1])
    n = len(points)
    coords = []
    for i, value in enumerate(values):
        x = pad + (width - pad - 14) * (i / (n - 1) if n > 1 else 0.5)
        y = top + (peak - value) / peak * (height - top - bottom)
        coords.append((x, y))
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    area = (f"{coords[0][0]:.1f},{height-bottom} " + pts +
            f" {coords[-1][0]:.1f},{height-bottom}")
    first = _esc(str(points[0].get("date") or "")[5:])
    last = _esc(str(points[-1].get("date") or "")[5:])
    lx, ly = coords[-1]
    return (
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
        f'aria-label="记忆增长曲线">'
        f'<polygon points="{area}" fill="#8b5cff" fill-opacity=".22"/>'
        f'<polyline fill="none" stroke="#8b5cff" stroke-opacity=".3" '
        f'stroke-width="5" points="{pts}"/>'
        f'<polyline class="trend-line" fill="none" stroke="#8b5cff" '
        f'stroke-width="2" points="{pts}"/>'
        f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="3.5" fill="#8b5cff">'
        f'<title>累计记忆 {values[-1]} 条</title></circle>'
        f'<circle class="halo" cx="{lx:.1f}" cy="{ly:.1f}" r="8" '
        f'fill="none" stroke="#8b5cff" stroke-opacity=".55"/>'
        f'<text x="4" y="{top+4}" class="svg-label">{peak}</text>'
        f'<text x="{pad}" y="{height-6}" class="svg-label">{first}</text>'
        f'<text x="{width-14}" y="{height-6}" text-anchor="end" '
        f'class="svg-label">{last} · 累计 {values[-1]} 条</text></svg>')


def _pct_text(rate) -> str:
    value = _finite_float(rate)
    return "—" if value is None else f"{max(0.0, min(1.0, value))*100:.0f}%"


def collab_bars_svg(collab: dict, width: int = 720) -> str:
    agents = _viz_rows(
        (collab or {}).get("agents")
        if isinstance(collab, dict) else None, 24)
    width = _viz_width(width)
    if not agents:
        return '<p class="empty">暂无协作任务记录。</p>'
    row_h, label_w = 26, 170
    height = row_h * len(agents) + 8
    peak = max([_viz_count(a.get("total")) for a in agents] + [1])
    parts = []
    for i, agent in enumerate(agents):
        total = _viz_count(agent.get("total"))
        done = min(total, _viz_count(agent.get("completed")))
        y = 6 + i * row_h
        bar_w = (width - label_w - 190) * total / peak
        done_w = bar_w * done / total if total else 0
        parts.append(
            f'<text x="4" y="{y+14}" class="svg-label">'
            f'{_esc(str(agent.get("agent") or "")[:24])}</text>'
            f'<rect x="{label_w}" y="{y+3}" width="{max(2.0, bar_w):.1f}" '
            f'height="13" rx="3" fill="#ffb020" fill-opacity=".55">'
            f'<title>{_esc(str(agent.get("agent") or "")[:80])} '
            f'共 {total} 任务</title></rect>'
            f'<rect x="{label_w}" y="{y+3}" width="{max(0.0, done_w):.1f}" '
            f'height="13" rx="3" fill="#8b5cff" fill-opacity=".9"/>'
            f'<text x="{label_w+bar_w+8:.1f}" y="{y+14}" '
            f'class="svg-label">{total} · 成功 '
            f'{_pct_text(agent.get("success_rate"))} · 审计 PASS '
            f'{_viz_count(agent.get("audit_pass"))}/FAIL '
            f'{_viz_count(agent.get("audit_fail"))}</text>')
    return (f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="协作智能体任务量">{"".join(parts)}</svg>')


def budget_bars_svg(budget: dict, width: int = 720) -> str:
    goals = _viz_rows(
        (budget or {}).get("goals")
        if isinstance(budget, dict) else None, 24)
    width = _viz_width(width)
    if not goals:
        return '<p class="empty">暂无目标预算数据。</p>'
    row_h, label_w = 26, 230
    height = row_h * len(goals) + 8
    track = width - label_w - 150
    parts = []
    for i, goal in enumerate(goals):
        util = _finite_float(goal.get("utilization"))
        ratio = max(0.0, min(1.0, util)) if util is not None else 0.0
        y = 6 + i * row_h
        color = ("#ff4d6d" if ratio >= 1 else
                 "#ffb020" if ratio >= 0.8 else "#00b7ff")
        parts.append(
            f'<text x="4" y="{y+14}" class="svg-label">'
            f'{_esc(str(goal.get("title") or "")[:26])}</text>'
            f'<rect x="{label_w}" y="{y+3}" width="{track}" height="13" '
            f'rx="3" fill="#1d3557"/>'
            f'<rect x="{label_w}" y="{y+3}" '
            f'width="{max(2.0, track*ratio):.1f}" height="13" rx="3" '
            f'fill="{color}" fill-opacity=".9">'
            f'<title>{_esc(str(goal.get("title") or "")[:80])} 利用率 '
            f'{_pct_text(util)}</title></rect>'
            f'<text x="{width-142}" y="{y+14}" class="svg-label">'
            f'{_pct_text(util)} · {_viz_count(goal.get("steps_used"))}/'
            f'{_viz_count(goal.get("steps_cap"))} 步</text>')
    return (f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" '
            f'aria-label="目标终身预算利用率">{"".join(parts)}</svg>')


def _performance_html(perf: dict) -> str:
    daily = _viz_rows(
        (perf or {}).get("daily")
        if isinstance(perf, dict) else None, 90)
    rated = [p for p in daily if p.get("success_rate") is not None]
    if not rated:
        return '<p class="empty">绩效走势待积累。</p>'
    rows = "".join(
        f"<tr><td>{_esc(str(p.get('date') or '')[5:])}</td>"
        f"<td>{_pct_text(p.get('success_rate'))}</td>"
        f"<td>{_viz_count(p.get('completed'))}/"
        f"{_viz_count(p.get('total'))}</td></tr>" for p in rated)
    return ('<div class="tablewrap"><table><tr><th>日期</th>'
            '<th>成功率</th><th>完成/总数</th></tr>'
            + rows + "</table></div>")


def _anomalies_html(anomalies: list) -> str:
    if not anomalies:
        return ('<p class="empty">近窗口未检出趋势异常'
                '（中位数/MAD 稳健口径，只标注不处置）。</p>')
    items = "".join(
        f"<li>⚠️ {_esc(str(a.get('note') or '')[:200])}</li>"
        for a in _viz_rows(anomalies, 50))
    return f"<ul>{items}</ul>"


def _visualization_section(viz: dict) -> str:
    head = '<section class="card"><h2>数据图表 CHARTS</h2>'
    viz = viz or {}
    if viz.get("error"):
        return (head + '<p class="note">图表数据读取失败'
                f'（{_esc(viz["error"])}）。</p></section>')
    days = _viz_count(viz.get("days")) or 14
    distribution = viz.get("tool_distribution") or {}
    activity = viz.get("activity") or {}
    return (head
            + f'<p class="empty">真实聚合 · 近 {days} 天 · '
              '缺失数据源对应图表自动降级，不编造</p>'
            + '<div class="viz-grid"><div>'
            + f'<h3>按日完成量（近 {days} 天）</h3>'
            + (daily_bar_svg(viz.get("daily_tasks") or [])
               or '<p class="empty">暂无任务记录。</p>')
            + '</div><div><h3>任务成功率</h3>'
            + success_donut_svg(viz.get("success") or {})
            + '</div></div>'
            + '<h3>工具调用分布</h3>'
            + (f'<p class="empty">共 {_count(distribution.get("total"))} '
               f'次调用（来源 {_esc(distribution.get("source"))}）</p>'
               if distribution else "")
            + tool_bars_svg(distribution)
            + '<h3>智能体活动热力（近 7 天 × 24 小时）</h3>'
            + (f'<p class="empty">活动总量 '
               f'{_count(activity.get("total"))}（任务+工具调用）</p>'
               if activity else "")
            + activity_heatmap_svg(activity)
            + f'<h3>记忆增长曲线（近 {days} 天）</h3>'
            + memory_growth_svg(viz.get("memory_growth") or {})
            + '<h3>协作：智能体任务量与审计裁决</h3>'
            + collab_bars_svg(viz.get("collaboration") or {})
            + '<h3>绩效：每日成功率</h3>'
            + _performance_html(viz.get("performance") or {})
            + '<h3>预算：目标终身预算利用率</h3>'
            + budget_bars_svg(viz.get("budget") or {})
            + '<h3>趋势异常标注</h3>'
            + _anomalies_html(viz.get("anomalies") or [])
            + "</section>")


def _topology_section(topology: dict) -> str:
    head = '<section class="card"><h2>智能体拓扑 TOPOLOGY</h2>'
    topology = topology or {}
    if topology.get("error") or not topology.get("nodes"):
        return (head + '<p class="empty">拓扑数据暂不可用'
                + (f'（{_esc(topology["error"])}）'
                   if topology.get("error") else "")
                + '。</p></section>')
    rows = "".join(
        f"<tr><td>{_esc(n.get('name'))}</td>"
        f"<td>{_esc(n.get('role'))}</td>"
        f"<td>{_badge(bool(n.get('enabled')), '已启用', '待启用')}</td>"
        f"<td>{_len(n.get('permissions') or [])} 项能力</td></tr>"
        for n in topology["nodes"])
    return (head
            + '<p class="empty">总经理派单 · 专业智能体执行 · '
              '审计员独立复核裁决（角色隔离，审计员不作执行器）</p>'
            + topology_svg(topology)
            + '<div class="tablewrap"><table><tr><th>智能体</th>'
              '<th>角色</th><th>状态</th><th>能力</th></tr>'
            + rows + "</table></div></section>")


def _health_section(health: dict) -> str:
    head = '<section class="card"><h2>健康与告警 HEALTH &amp; ALERTS</h2>'
    health = health or {}
    if health.get("error"):
        return (head + '<p class="note">健康检查读取失败'
                f'（{_esc(health["error"])}）。</p></section>')
    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    checks = "".join(
        f"<tr><td>{icons.get(c['status'], '?')} {_esc(c['name'])}</td>"
        f"<td>{_esc(c['detail'])}</td></tr>"
        for c in health.get("checks") or [])
    alerts = (health.get("alerts") or {}).get("alerts") or []
    alert_rows = "".join(
        f"<tr><td>{_esc(a.get('severity'))}</td>"
        f"<td>{_esc(a.get('source'))}/{_esc(a.get('category'))}</td>"
        f"<td>{_esc(str(a.get('message') or '')[:160])}</td>"
        f"<td>{'已确认' if a.get('acknowledged') else '未确认'}"
        f" x{_count(a.get('occurrences', 1))}</td></tr>" for a in alerts[:10])
    alert_html = (
        '<div class="tablewrap"><table><tr><th>级别</th><th>来源</th>'
        "<th>告警</th><th>状态</th></tr>" + alert_rows
        + "</table></div>") if alert_rows else \
        '<p class="empty">告警中心暂无告警。✅</p>'
    return (head
            + f'<p class="empty">健康分 <b>{_esc(health.get("score"))}'
              f'/100</b>（{_esc(health.get("status"))}）· '
              '审计哈希链校验 · <code>py tools\\health.py</code> 自检 · '
              '确认告警 <code>/alerts ack &lt;id&gt;</code></p>'
            + '<div class="tablewrap"><table><tr><th>检查项</th>'
              "<th>结果</th></tr>" + checks + "</table></div>"
            + alert_html + "</section>")


def _audit_section(audit: dict) -> str:
    head = '<section class="card"><h2>最近审计</h2>'
    if not audit.get("database"):
        return (head + '<p class="empty">暂无审计数据库'
                '（data/tool_audit.sqlite3 不存在）。</p></section>')
    if audit.get("error"):
        return (head + f'<p class="note">审计库读取失败'
                f'（{_esc(audit["error"])}）。</p></section>')
    rows = "".join(
        f"<tr><td>{_esc(r['at'])}</td><td>{_esc(r['agent_id'])}</td>"
        f"<td>{_esc(r['tool_id'])}</td><td>{_esc(r['status'])}</td></tr>"
        for r in audit.get("recent", []))
    return (head + f'<p class="empty">共 {_count(audit.get("total_rows"))} 行，'
            '最近 5 条：</p>'
            "<div class=\"tablewrap\"><table><tr><th>时间</th><th>智能体</th><th>工具</th>"
            "<th>状态</th></tr>" + rows + "</table></div></section>")



def _light(label: str, state: str) -> str:
    return (f'<span class="light"><span class="dot {state}"></span>'
            f'{_esc(label)}</span>')


def _header(dashboard: dict) -> str:
    comp = dashboard["status"]["components"]
    lights = "".join([
        _light("Guardian " + ("齐全" if comp["guardian"]["modules_present"]
                              else "缺失"),
               "on" if comp["guardian"]["modules_present"] else "warn"),
        _light("Listener 未启动", ""),
        _light("SCM 未安装", ""),
        _light("模型 provider " + ("已启用" if
               comp["model_provider"]["transport_enabled"] else "未启用"),
               "on" if comp["model_provider"]["transport_enabled"] else ""),
        _light("OKX 只读 " + ("已启用" if
               comp["okx_readonly"]["transport_enabled"] else "未启用"),
               "on" if comp["okx_readonly"]["transport_enabled"] else ""),
    ])
    return (
        '<header class="card"><div>'
        '<div class="eyebrow">XG PLATFORM · COMMAND DECK</div>'
        "<h1>轩哥AI智能体平台 · 本地仪表盘</h1>"
        f'<div class="sub">生成时间 {_esc(dashboard["generated_at"])}'
        " · 本地静态文件，离线可开 · "
        '<span class="note">全部为模拟/纸面状态，非实盘，'
        "不构成投资建议</span></div>"
        f'<div class="lights">{lights}</div></div>'
        '<div class="clock"><span id="clock">--:--:--</span>'
        "<small>LOCAL TIME</small></div></header>")


def _kpi_section(dashboard: dict) -> str:
    status = dashboard["status"]
    cards = [
        ("测试基线 TESTS",
         _count(status['tests']['static_test_count']),
         _esc(status["tests"]["last_recorded_windows_baseline"]
              or "无记录"), ""),
    ]
    accounts = [a for a in dashboard["paper_accounts"] if "status" in a]
    if accounts:
        equity = sum(_finite_float(a["status"].get("equity")) or 0.0
                     for a in accounts)
        initial = sum(_finite_float(a["status"].get("initial_cash"))
                      or 0.0 for a in accounts)
        pnl = equity - initial
        cards.append(("模拟权益 EQUITY", _num(equity),
                      f"总盈亏 {_num(pnl)}", ""))
    else:
        cards.append(("模拟权益 EQUITY", "未启用",
                      "paper trading 待启用", ""))
    for entry in dashboard["backtests"]:
        if "rows" not in entry:
            continue
        meta = entry["meta"]
        best = max(entry["rows"],
                   key=lambda r: _finite_float(
                       r.get("total_return_pct"))
                   if _finite_float(r.get("total_return_pct"))
                   is not None else float("-inf"))
        closes = [getattr(c, "close", None) for c in entry["candles"]]
        step = max(1, len(closes) // 60)
        cards.append((
            f"{meta.get('inst_id') or entry['file']} 最佳策略",
            _pct_points(best.get("total_return_pct")),
            _esc(best["strategy"]) + " · 模拟回测",
            _sparkline(closes[::step])))
    agents = dashboard.get("agents") or {}
    cards.append(("智能体记忆 MEMORY",
                  _count(agents.get("memory_count", 0)),
                  "长期记忆条数", ""))
    goals = dashboard.get("goals") or {}
    cards.append(("自主目标 GOALS",
                  _len(goals.get("goals") or []),
                  "已完成 " + _count((goals.get("counts") or {}).get(
                      "completed", 0)) + " 个", ""))
    knowledge = dashboard.get("knowledge") or {}
    cards.append(("知识库 KNOWLEDGE",
                  _count(knowledge.get("count", 0)),
                  "条目 · 来源标注", ""))
    evaluation = dashboard.get("evaluation") or {}
    eval_tasks = evaluation.get("tasks") or {}
    cards.append(("任务成功率 SUCCESS",
                  _pct_frac(eval_tasks.get("success_rate")),
                  f"复盘 {_count((evaluation.get('reviews') or {}).get('total', 0))} 条"
                  + (" · 待优化技能 "
                     + _len(evaluation.get(
                         "skills_needing_optimization") or [])
                     if evaluation.get("skills_needing_optimization")
                     else ""), ""))
    health = dashboard.get("health") or {}
    cards.append(("健康分 HEALTH",
                  _num(health.get("score"), 0),
                  f"未确认告警 {_count((health.get('alerts') or {}).get('unacknowledged', 0))} 条",
                  ""))
    backups = dashboard.get("backups") or {}
    cards.append(("数据备份 BACKUP",
                  _count(backups.get("total", 0)),
                  "最近 " + _esc(backups.get("latest") or "无"), ""))
    plugins_data = dashboard.get("plugins") or {}
    cards.append(("插件 PLUGINS",
                  f"{_count(plugins_data.get('enabled_count', 0))}/"
                  f"{_len(plugins_data.get('plugins') or [])}",
                  "已启用/总数 · 默认禁用", ""))
    queue_data = dashboard.get("queue") or {}
    queue_counts = queue_data.get("counts") or {}
    cards.append(("任务队列 QUEUE",
                  _count(queue_counts.get("queued", 0)),
                  f"排队中 · done {_count(queue_counts.get('done', 0))}"
                  f" · failed {_count(queue_counts.get('failed', 0))}",
                  ""))
    rules_data = dashboard.get("rules") or {}
    cards.append(("自动化规则 RULES",
                  f"{_count(rules_data.get('enabled_count', 0))}/"
                  f"{_count(rules_data.get('total', 0))}",
                  "已启用/总数 · 默认无规则", ""))
    sched_data = dashboard.get("scheduler") or {}
    cards.append(("调度心跳 SCHEDULER",
                  "停滞" if sched_data.get("stale") else
                  "正常" if sched_data.get("last_tick_at") else "未挂载",
                  "上次 tick " + _esc(
                      str(sched_data.get("last_tick_at") or "-")[:16]),
                  ""))
    cards.append(("待审批 APPROVALS",
                  _count(agents.get("pending_approvals", 0)),
                  "写请求待人工决定", ""))
    audit = status["audit"]
    cards.append(("审计记录 AUDIT",
                  _count(audit.get("total_rows") or 0),
                  "工具审计总行数", ""))
    def _kpi_html(card):
        k, v, d, spark = card
        # 纯数字 KPI 加滚动动画锚点（JS 数字滚动，终值与原文一致）
        plain = str(v).replace(",", "")
        attr = ""
        try:
            number = float(plain)
            if math.isfinite(number) and "<" not in str(v):
                decimals = len(plain.split(".")[1]) \
                    if "." in plain else 0
                attr = (f' data-count="{number}"'
                        f' data-decimals="{decimals}"')
        except ValueError:
            attr = ""
        return (f'<div class="kpi"><div class="k">{_esc(k)}</div>'
                f'<div class="v"{attr}>{v}</div>'
                f'<div class="d">{d}</div>{spark}</div>')

    return '<section class="kpis">' + "".join(
        _kpi_html(card) for card in cards) + "</section>"


_JS = """
<script>
(function(){var el=document.getElementById('clock');
function tick(){var d=new Date();
el.textContent=[d.getHours(),d.getMinutes(),d.getSeconds()]
.map(function(n){return String(n).padStart(2,'0')}).join(':');}
tick();setInterval(tick,1000);})();
(function(){ /* KPI 数字滚动（尊重 reduced-motion，终值精确） */
if(window.matchMedia&&matchMedia('(prefers-reduced-motion: reduce)').matches)
return;
document.querySelectorAll('[data-count]').forEach(function(el){
var target=parseFloat(el.getAttribute('data-count'));
var dec=parseInt(el.getAttribute('data-decimals')||'0',10);
if(!isFinite(target))return;
var start=null,dur=1100;
function fmt(n){return n.toLocaleString('en-US',
{minimumFractionDigits:dec,maximumFractionDigits:dec});}
function step(ts){if(!start)start=ts;
var p=Math.min(1,(ts-start)/dur);var e=1-Math.pow(1-p,3);
el.textContent=fmt(target*e);
if(p<1)requestAnimationFrame(step);else el.textContent=fmt(target);}
requestAnimationFrame(step);});})();
</script>
"""


def render_html(dashboard: dict) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,'
        'initial-scale=1">'
        '<meta http-equiv="Content-Security-Policy" content="'
        "default-src 'none'; style-src 'unsafe-inline'; "
        "script-src 'unsafe-inline'; img-src data:; "
        "base-uri 'none'; form-action 'none'\">"
        "<title>轩哥AI智能体平台 · 本地仪表盘</title>"
        f"<style>{_CSS}</style></head><body><main>"
        + _header(dashboard)
        + _kpi_section(dashboard)
        + _status_section(dashboard["status"])
        + _trends_section(dashboard.get("trends") or {})
        + _visualization_section(dashboard.get("visualization") or {})
        + _topology_section(dashboard.get("topology") or {})
        + _health_section(dashboard.get("health") or {})
        + _queue_section(dashboard.get("queue") or {})
        + _scheduler_section(dashboard.get("scheduler") or {})
        + _rules_section(dashboard.get("rules") or {})
        + _agents_section(dashboard["agents"])
        + _goals_section(dashboard.get("goals") or {})
        + _skills_section(dashboard.get("skills") or {})
        + _plugins_section(dashboard.get("plugins") or {})
        + _knowledge_section(dashboard.get("knowledge") or {})
        + _evaluation_section(dashboard.get("evaluation") or {})
        + _reports_section(dashboard.get("reports") or {})
        + _backups_section(dashboard.get("backups") or {})
        + _benchmark_section(dashboard.get("benchmark") or {})
        + _paper_section(dashboard["paper_accounts"])
        + _backtest_section(dashboard["backtests"])
        + _strategy_lab_section(dashboard.get("strategy_lab") or {})
        + _audit_section(dashboard["status"]["audit"])
        + "<footer>轩哥AI智能体平台 · tools/dashboard.py 生成 · "
          "历史模拟不代表未来收益</footer>"
        + _JS
        + "</main></body></html>\n")


def generate(data_dir: Path | None = None,
             output: Path | None = None,
             audit_db: str | None = None) -> Path:
    data_dir = Path(data_dir) if data_dir else ROOT / "data"
    output = Path(output) if output else data_dir / "dashboard.html"
    page = render_html(collect_dashboard(data_dir, audit_db))
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(output.suffix + ".tmp")
    tmp.write_text(page, encoding="utf-8")
    os.replace(tmp, output)
    return output


def _utf8_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None,
                        help="data directory (default: <repo>/data)")
    parser.add_argument("--output", default=None,
                        help="output HTML (default: <data>/dashboard.html)")
    parser.add_argument("--audit-db", default=None,
                        help="path to tool audit sqlite DB (read-only)")
    args = parser.parse_args(argv)
    path = generate(
        Path(args.data_dir) if args.data_dir else None,
        Path(args.output) if args.output else None,
        args.audit_db)
    print(f"仪表盘已生成: {path}")
    print("用浏览器打开该文件即可（离线，无需服务器）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
