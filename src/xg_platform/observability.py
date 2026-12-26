"""智能体可观测性：健康检查、审计哈希链、统一告警中心。

零成本、离线、只读自检（告警落本地 SQLite）。不启动 Listener/SCM，
不发网络请求，不读凭据值。

审计哈希链：tool_audit / coordination_audit / write_audit /
console_audit / federation_audit 每行带
chain_seq（连续序号）、prev_hash（前条 row_hash）、row_hash
（sha256(prev_hash + seq + 不可变字段规范 JSON)）。校验可发现
篡改、删除、插入与重排。历史行在首次 ensure 时按 rowid 顺序
回填建链（回填前的篡改不可追溯，此后全程可验）。
tool_audit 的 status/finished_at/output_chars 为完成时更新字段，
不纳入哈希（纳入不可变字段：audit_id/at/agent/tool/capability/
arguments_digest）；其余两表全字段纳入。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GENESIS_HASH = "0" * 64

# table -> (db filename, hash fields)
AUDIT_CHAINS = {
    "tool_audit": ("tool_audit.sqlite3",
                   ("audit_id", "at", "agent_id", "tool_id",
                    "capability", "arguments_digest")),
    "coordination_audit": ("coordination_audit.sqlite3",
                           ("at", "event", "from_role", "to_role",
                            "envelope_id", "detail")),
    "write_audit": ("approvals.sqlite3",
                    ("audit_id", "at", "request_id", "event",
                     "actor", "detail")),
    "console_audit": ("console_audit.sqlite3",
                      ("audit_id", "at", "kind", "endpoint",
                       "status", "detail")),
    # 联邦委托/共享决策留痕（v0.5）：detail 只存脱敏预览+摘要，
    # 任务原文/记忆内容/密钥永不入链。
    "federation_audit": ("federation_audit.sqlite3",
                         ("audit_id", "at", "event", "peer_instance",
                          "decision", "detail_preview",
                          "detail_digest")),
}

SEVERITIES = ("info", "warning", "critical")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _row_hash(prev_hash: str, seq: int, payload: dict) -> str:
    raw = json.dumps(
        {"prev": prev_hash, "seq": seq, "fields": payload},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


# ------------------------------------------------------------ 哈希链
def ensure_chain_columns(db: sqlite3.Connection, table: str,
                         hash_fields: tuple[str, ...]) -> None:
    """加链列并回填历史行（幂等）。调用方负责事务/提交。"""
    columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    if not columns:
        return
    for name, kind in (("chain_seq", "INTEGER"),
                       ("prev_hash", "TEXT"), ("row_hash", "TEXT")):
        if name not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
    rows = db.execute(
        f"SELECT rowid, {', '.join(hash_fields)} FROM {table} "
        "WHERE row_hash IS NULL ORDER BY rowid").fetchall()
    if not rows:
        return
    last = db.execute(
        f"SELECT chain_seq, row_hash FROM {table} "
        "WHERE row_hash IS NOT NULL ORDER BY chain_seq DESC LIMIT 1"
    ).fetchone()
    seq = int(last[0]) if last else 0
    prev = str(last[1]) if last else GENESIS_HASH
    for row in rows:
        seq += 1
        payload = {f: row[i + 1] for i, f in enumerate(hash_fields)}
        digest = _row_hash(prev, seq, payload)
        db.execute(
            f"UPDATE {table} SET chain_seq=?, prev_hash=?, row_hash=? "
            "WHERE rowid=?", (seq, prev, digest, row[0]))
        prev = digest


def chain_values(db: sqlite3.Connection, table: str,
                 payload: dict) -> tuple[int, str, str]:
    """为新行计算 (chain_seq, prev_hash, row_hash)。须在写事务内调用。"""
    last = db.execute(
        f"SELECT chain_seq, row_hash FROM {table} "
        "WHERE row_hash IS NOT NULL ORDER BY chain_seq DESC LIMIT 1"
    ).fetchone()
    seq = (int(last[0]) + 1) if last else 1
    prev = str(last[1]) if last else GENESIS_HASH
    return seq, prev, _row_hash(prev, seq, payload)


def verify_chain(db: sqlite3.Connection, table: str,
                 hash_fields: tuple[str, ...]) -> dict:
    """校验哈希链：序号连续、prev 链接、row_hash 重算一致。"""
    columns = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
    if not columns:
        return {"table": table, "available": False, "ok": True,
                "rows": 0, "issues": []}
    if not {"chain_seq", "prev_hash", "row_hash"} <= columns:
        count = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        return {"table": table, "available": True, "ok": count == 0,
                "rows": count,
                "issues": ["哈希链列缺失（旧库未迁移）"] if count else []}
    rows = db.execute(
        f"SELECT chain_seq, prev_hash, row_hash, "
        f"{', '.join(hash_fields)} FROM {table} "
        "ORDER BY chain_seq").fetchall()
    issues: list[str] = []
    prev = GENESIS_HASH
    for index, row in enumerate(rows, start=1):
        seq, prev_hash, row_hash = row[0], row[1], row[2]
        if seq != index:
            issues.append(f"序号不连续：期望 {index} 实际 {seq}")
        if prev_hash != prev:
            issues.append(f"seq={seq} prev_hash 链接断裂")
        payload = {f: row[i + 3] for i, f in enumerate(hash_fields)}
        if row_hash != _row_hash(prev_hash or "", int(seq or 0), payload):
            issues.append(f"seq={seq} row_hash 不匹配（疑似篡改）")
        prev = row_hash or prev
        if len(issues) >= 10:
            break
    return {"table": table, "available": True, "ok": not issues,
            "rows": len(rows), "issues": issues}


def verify_audit_chains(data_dir: Path) -> list[dict]:
    results = []
    for table, (filename, fields) in AUDIT_CHAINS.items():
        path = Path(data_dir) / filename
        if not path.is_file():
            results.append({"table": table, "available": False,
                            "ok": True, "rows": 0, "issues": [],
                            "database": filename})
            continue
        try:
            with closing(sqlite3.connect(
                    f"file:{path}?mode=ro", uri=True)) as db:
                result = verify_chain(db, table, fields)
        except sqlite3.Error as exc:
            result = {"table": table, "available": True, "ok": False,
                      "rows": 0, "issues": [f"读取失败 {type(exc).__name__}"]}
        result["database"] = filename
        results.append(result)
    return results


# ------------------------------------------------------------ 告警中心
class AlertStore:
    """统一告警表（data/agent_state.sqlite3 / platform_alerts）。

    同 dedupe_key 未确认告警合并计数，不刷屏；确认后同 key 可再报。
    """

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS platform_alerts (
                    alert_id TEXT PRIMARY KEY, at TEXT NOT NULL,
                    last_at TEXT NOT NULL, source TEXT NOT NULL,
                    severity TEXT NOT NULL, category TEXT NOT NULL,
                    message TEXT NOT NULL, dedupe_key TEXT NOT NULL,
                    occurrences INTEGER NOT NULL DEFAULT 1,
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    ack_at TEXT)""")
            db.commit()

    def raise_alert(self, *, source: str, severity: str, category: str,
                    message: str, dedupe_key: str | None = None,
                    now: datetime | None = None) -> dict:
        if severity not in SEVERITIES:
            raise ValueError(f"severity must be one of {SEVERITIES}")
        stamp = (now or _now()).isoformat()
        key = dedupe_key or f"{source}:{category}:{message[:80]}"
        with closing(sqlite3.connect(self.db_path, timeout=30,
                                     isolation_level=None)) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT alert_id, occurrences FROM platform_alerts "
                "WHERE dedupe_key=? AND acknowledged=0", (key,)).fetchone()
            if row:
                db.execute(
                    "UPDATE platform_alerts SET last_at=?, message=?, "
                    "severity=?, occurrences=occurrences+1 "
                    "WHERE alert_id=?",
                    (stamp, message[:500], severity, row[0]))
                alert_id, occurrences = row[0], row[1] + 1
            else:
                alert_id = f"alert-{uuid.uuid4().hex[:12]}"
                occurrences = 1
                db.execute(
                    "INSERT INTO platform_alerts VALUES "
                    "(?,?,?,?,?,?,?,?,1,0,NULL)",
                    (alert_id, stamp, stamp, source, severity, category,
                     message[:500], key))
            db.commit()
        return {"alert_id": alert_id, "occurrences": occurrences,
                "severity": severity, "category": category,
                "message": message[:500]}

    def list_alerts(self, *, unacknowledged_only: bool = False,
                    limit: int = 20) -> list[dict]:
        query = "SELECT * FROM platform_alerts"
        if unacknowledged_only:
            query += " WHERE acknowledged=0"
        query += " ORDER BY last_at DESC LIMIT ?"
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(query, (limit,))]

    def acknowledge(self, alert_id: str,
                    now: datetime | None = None) -> bool:
        with closing(sqlite3.connect(self.db_path)) as db:
            updated = db.execute(
                "UPDATE platform_alerts SET acknowledged=1, ack_at=? "
                "WHERE alert_id=? AND acknowledged=0",
                ((now or _now()).isoformat(), alert_id)).rowcount
            db.commit()
        return updated == 1

    def unacknowledged_count(self) -> int:
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute(
                "SELECT COUNT(*) FROM platform_alerts "
                "WHERE acknowledged=0").fetchone()[0]


def collect_alerts(data_dir: Path, limit: int = 20) -> dict:
    """合并统一告警 + 调度器告警（只读，缺失降级）。"""
    data_dir = Path(data_dir)
    alerts: list[dict] = []
    state_db = data_dir / "agent_state.sqlite3"
    if state_db.is_file():
        try:
            with closing(sqlite3.connect(
                    f"file:{state_db}?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                tables = {r[0] for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                if "platform_alerts" in tables:
                    alerts += [dict(r) for r in db.execute(
                        "SELECT alert_id, last_at AS at, source, severity,"
                        " category, message, occurrences, acknowledged "
                        "FROM platform_alerts ORDER BY last_at DESC "
                        "LIMIT ?", (limit,))]
                if "scheduler_alerts" in tables:
                    alerts += [{
                        "alert_id": r["alert_id"], "at": r["at"],
                        "source": "scheduler", "severity": r["severity"],
                        "category": "scheduled_task",
                        "message": r["message"], "occurrences": 1,
                        "acknowledged": r["acknowledged"]}
                        for r in db.execute(
                            "SELECT * FROM scheduler_alerts "
                            "ORDER BY at DESC LIMIT ?", (limit,))]
        except sqlite3.Error:
            pass
    alerts.sort(key=lambda a: a.get("at") or "", reverse=True)
    unacked = [a for a in alerts if not a.get("acknowledged")]
    return {"alerts": alerts[:limit], "unacknowledged": len(unacked),
            "critical_unacknowledged": sum(
                1 for a in unacked if a.get("severity") == "critical")}


# ------------------------------------------------------------ 健康检查
def _check(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def collect_health(root: Path | None = None,
                   data_dir: Path | None = None,
                   *, raise_alerts: bool = False) -> dict:
    """各组件自检 → 健康分（100 起扣）+ 问题清单。只读，不联网。"""
    root = Path(root) if root else ROOT
    data_dir = Path(data_dir) if data_dir else root / "data"
    checks: list[dict] = []

    # 磁盘空间
    try:
        usage = shutil.disk_usage(data_dir if data_dir.exists() else root)
        free_gb = usage.free / (1024 ** 3)
        status = "ok" if free_gb >= 5 else "warn" if free_gb >= 1 else "fail"
        checks.append(_check("磁盘空间", status,
                             f"可用 {free_gb:.1f} GB"))
    except OSError as exc:
        checks.append(_check("磁盘空间", "warn",
                             f"无法读取 {type(exc).__name__}"))

    # 配置有效性
    config_issues = []
    try:
        from xg_platform.registry import load_registry
        agents = load_registry(root / "config" / "agents.json")
        enabled = sum(1 for a in agents.values() if a.enabled)
        config_detail = f"agents.json {len(agents)} 个智能体（启用 {enabled}）"
    except Exception as exc:  # 配置损坏必须暴露
        config_issues.append(f"agents.json {type(exc).__name__}")
        config_detail = ""
    for name in ("write_policy.json", "web_fetch.json",
                 "code_sandbox.json", "model_providers.json"):
        path = root / "config" / name
        if not path.exists():
            continue
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            config_issues.append(f"{name} 解析失败")
    checks.append(_check(
        "配置有效性", "fail" if config_issues else "ok",
        "；".join(config_issues) or config_detail))

    # 数据库完整性
    db_files = sorted(data_dir.glob("*.sqlite3")) if data_dir.is_dir() else []
    if not db_files:
        checks.append(_check("数据库完整性", "warn",
                             "data/ 下尚无数据库（未初始化）"))
    for path in db_files:
        try:
            with closing(sqlite3.connect(
                    f"file:{path}?mode=ro", uri=True)) as db:
                result = db.execute(
                    "PRAGMA integrity_check").fetchone()[0]
            checks.append(_check(
                f"数据库 {path.name}",
                "ok" if result == "ok" else "fail",
                "integrity_check ok" if result == "ok" else str(result)[:200]))
        except sqlite3.Error as exc:
            checks.append(_check(f"数据库 {path.name}", "fail",
                                 f"读取失败 {type(exc).__name__}"))

    # 审计链
    for chain in verify_audit_chains(data_dir):
        if not chain["available"] \
                and chain["table"] in ("console_audit",
                                       "federation_audit"):
            # 控制台手动运行、联邦离线骨架：未运行过不扣分。
            checks.append(_check(f"审计链 {chain['table']}", "ok",
                                 "未运行（暂无审计）"))
        elif not chain["available"]:
            checks.append(_check(f"审计链 {chain['table']}", "warn",
                                 f"{chain['database']} 不存在（暂无审计）"))
        elif chain["ok"]:
            checks.append(_check(f"审计链 {chain['table']}", "ok",
                                 f"{chain['rows']} 行哈希链完整"))
        else:
            checks.append(_check(f"审计链 {chain['table']}", "fail",
                                 "；".join(chain["issues"][:3])))

    # 记忆 / 知识库状态
    for label, filename, table in (
            ("长期记忆", "agent_memory.sqlite3", "agent_memories"),
            ("知识库", "knowledge.sqlite3", "knowledge_docs")):
        path = data_dir / filename
        count = None
        if path.is_file():
            try:
                with closing(sqlite3.connect(
                        f"file:{path}?mode=ro", uri=True)) as db:
                    count = db.execute(
                        f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.Error:
                count = None
        checks.append(_check(
            label, "ok" if count is not None else "warn",
            f"{count} 条" if count is not None else "未初始化/不可读"))

    # 调度心跳：从未 tick = 自动调度未挂载（可选，不扣分）；
    # 曾经 tick 后长时间停滞才扣分并可进告警中心。
    try:
        from .scheduler_setup import collect_scheduler_health
        sched = collect_scheduler_health(data_dir)
        if sched["status"] == "never":
            checks.append(_check(
                "调度心跳", "ok",
                "从未 tick（自动调度未挂载，可选；"
                "tools/scheduler_setup.py scripts 生成挂载脚本）"))
        elif sched["stale"]:
            checks.append(_check(
                "调度心跳", "warn",
                f"已 {(sched['age_seconds'] or 0) // 60} 分钟未 tick"
                f"（上次 {str(sched['last_tick_at'])[:19]}），"
                "请检查 Windows 计划任务"))
        else:
            checks.append(_check(
                "调度心跳", "ok",
                f"上次 tick {str(sched['last_tick_at'])[:19]}，"
                f"下次预计 {str(sched['next_expected_at'])[:19]}"))
    except Exception as exc:
        checks.append(_check("调度心跳", "warn",
                             f"无法读取 {type(exc).__name__}"))

    # 未确认告警
    alerts = collect_alerts(data_dir)
    checks.append(_check(
        "未确认告警",
        "fail" if alerts["critical_unacknowledged"] else
        "warn" if alerts["unacknowledged"] else "ok",
        f"{alerts['unacknowledged']} 条未确认"
        f"（critical {alerts['critical_unacknowledged']}）"))

    deductions = {"warn": 5, "fail": 20}
    score = max(0, 100 - sum(deductions.get(c["status"], 0)
                             for c in checks))
    issues = [c for c in checks if c["status"] != "ok"]
    result = {
        "score": score,
        "status": "healthy" if score >= 90 else
                  "degraded" if score >= 60 else "critical",
        "checks": checks,
        "issues": issues,
        "alerts": alerts,
        "generated_at": _now().isoformat(),
    }
    if raise_alerts and issues:
        store = AlertStore(data_dir / "agent_state.sqlite3")
        for issue in issues:
            if issue["name"] == "未确认告警":
                continue  # 避免告警自举
            store.raise_alert(
                source="health", category="health_check",
                severity="critical" if issue["status"] == "fail"
                else "warning",
                message=f"{issue['name']}：{issue['detail']}",
                dedupe_key=f"health:{issue['name']}")
    return result


def format_health(health: dict) -> str:
    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    lines = [f"平台健康分 {health['score']}/100（{health['status']}）"]
    for check in health["checks"]:
        lines.append(f"{icons.get(check['status'], '?')} "
                     f"{check['name']}：{check['detail']}")
    if health["issues"]:
        lines.append(f"问题 {len(health['issues'])} 项，"
                     "详见上 ⚠️/❌；告警中心 /alerts 查看。")
    return "\n".join(lines)
