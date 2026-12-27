"""自动化深化（v0.8）：规则链分析、定时日历、效果评估。

全部只读聚合本地 SQLite（agent_state.sqlite3），不建库、不执行
规则/任务、不联网、不启动 Listener/SCM。规则链的运行时传播与
防环在 automation_rules（rule_executed 事件 + chain_id/深度
上限/同链防重复）；本模块提供：

- analyze_rule_chains：静态链图（边/环/最长链/通配警告），
  只分析不改规则，成环不等于会无限跑（运行时有界终止）。
  节点数有界、迭代 DFS，损坏/超长字段降级警告不崩溃。
- build_schedule_calendar：定时任务（scheduled_jobs）与定时
  规则（schedule 事件）未来 N 天发生时刻投影。投影前按 tick
  同口径复验定义（enabled 恰为 0/1、interval 范围、HH:MM、
  tool/action 白名单、冷却/每日上限范围），不合规标 invalid
  不投影为启用；次数按冷却与 daily_limit 封顶，过期锚点只
  投影下一次补跑+后续，不虚构错过周期。源数量/单源/总量
  预算在投影前扣除并明示截断。
- evaluate_automation_effectiveness：近 N 天规则/定时效果。
  成功率分母纳入 failed/rejected_invalid/detect_failed/
  未知状态/非法动作的 executed，不把失败洗成 100%；定时
  非 completed 终态（blocked/error/其他）算失败，running
  单列并对疑似卡死警告；失败处理成本覆盖全部失败类。
  SQL 窗口过滤+聚合+LIMIT，不全表加载到内存。

只读连接用 observability.readonly_uri（Path.as_uri 转义
# ? 空格等），路径含特殊字符不串库、不在外部建文件。
naive 时间戳统一按 UTC 解析（与调度 tick 一致）；daily
时刻按投影窗口时区解释并在标签中注明。库存在但相关表
皆缺失时 available=False 并警告，不静默报空。
"""
from __future__ import annotations

import json
import re
import sqlite3
import time as _time
from collections import Counter, defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .automation_rules import (
    ACTION_TYPES, COOLDOWN_MAX, COOLDOWN_MIN, DAILY_LIMIT_MAX,
    DAILY_LIMIT_MIN, MAX_CHAIN_DEPTH, RuleError, validate_condition)
from .observability import readonly_uri
from .readonly_agent_loop import READONLY_TOOL_IDS

MAX_CALENDAR_DAYS = 31
MAX_OCCURRENCES_PER_SOURCE = 500
MAX_OCCURRENCES_TOTAL = 2000
MAX_CALENDAR_SOURCES = 200
MAX_EFFECTIVENESS_DAYS = 365
MAX_CHAIN_NODES = 500
MAX_PER_RULE_ROWS = 100
MAX_INVALID_SOURCES = 50
MAX_WARNINGS = 50
MAX_TEXT_CHARS = 120
MAX_CONDITION_JSON_CHARS = 4096
RUNNING_STALE_SECONDS = 3600
# 定时任务 interval 口径与 agent_scheduler tick 复验一致。
JOB_INTERVAL_MIN = 60
JOB_INTERVAL_MAX = 30 * 86400
# 规则 schedule interval 口径与 automation_rules 校验一致。
RULE_INTERVAL_MIN = 300
RULE_INTERVAL_MAX = 7 * 24 * 3600
_DAILY_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_JOB_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_KNOWN_RULE_STATUSES = (
    "executed", "failed", "rejected_invalid", "detect_failed",
    "skipped_cooldown", "skipped_daily_limit",
    "skipped_chain_cycle", "skipped_chain_depth",
    "skipped_tick_cap", "skipped_concurrent", "skipped_disabled",
    "pending", "pending_approval", "unknown")
# 节省时间估算假设：每类成功动作若人工做约需分钟数。
# 仅为量级估算，调用方可覆盖；失败按处理耗时扣减。
DEFAULT_MANUAL_MINUTES = {
    "enqueue_task": 5,
    "generate_report": 15,
    "create_backup": 10,
    "notify_alert": 2,
    "scheduled_job": 10,
}
FAILURE_HANDLING_MINUTES = 5


def _aware(now: datetime | None) -> datetime:
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        raise ValueError("timestamp must be timezone-aware")
    return moment


def _clean_text(value: Any, limit: int = MAX_TEXT_CHARS) -> str:
    """DB/外部文本清洗：BLOB 解码、剥离控制字符、限长。

    防终端转义/换行伪造与超长名称放大输出（200KB 名称等）。
    """
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        text = bytes(value[: limit * 4]).decode(
            "utf-8", errors="replace")
    elif isinstance(value, str):
        text = value[: limit * 2]
    elif type(value) is int and abs(value) > 10 ** 18:
        text = f"{value:.6e}" if abs(value) < 10 ** 308 else "?"
    else:
        try:
            text = str(value)[: limit * 2]
        except (ValueError, OverflowError):
            text = "?"
    cleaned = "".join(
        ch if not (ord(ch) < 32 or 127 <= ord(ch) <= 159
                   or ord(ch) in (0x202A, 0x202B, 0x202C, 0x202D,
                                  0x202E, 0x2066, 0x2067, 0x2068,
                                  0x2069, 0xFEFF)) else " "
        for ch in text)
    return cleaned.strip()[:limit]


def _safe_int(value: Any, default: int = 0) -> int:
    if type(value) is int and abs(value) <= 10 ** 15:
        return value
    return default


def _parse_stamp(value: Any) -> datetime | None:
    """解析时间戳；naive 统一按 UTC（与调度 tick 一致）。"""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value[:128]).decode("utf-8", errors="replace")
    if not value or not isinstance(value, str) or len(value) > 64:
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except (ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _db_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "agent_state.sqlite3"


@contextmanager
def _readonly_db(db_path: Path, tables: tuple[str, ...]
                 ) -> Iterator[tuple[sqlite3.Connection | None,
                                     set[str], str | None]]:
    """只读打开库并探明相关表存在性。

    返回 (连接或 None, 存在的表集合, 错误类别或 None)；
    错误类别 "missing" 表示库文件不存在（未初始化），
    其余为异常类型名。URI 经 as_uri 转义，mode=ro 不建文件；
    progress handler 给查询总时限，防大库/损坏库挂死。
    """
    if not db_path.is_file():
        yield None, set(), "missing"
        return
    db = None
    try:
        db = sqlite3.connect(readonly_uri(db_path), uri=True,
                             timeout=2.0)
        db.row_factory = sqlite3.Row
        deadline = _time.monotonic() + 5.0
        db.set_progress_handler(
            lambda: 1 if _time.monotonic() > deadline else 0, 10000)
        db.execute("PRAGMA query_only=ON")
        marks = ",".join("?" for _ in tables)
        present = {str(r[0]) for r in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            f"AND name IN ({marks})", tables)}
        yield db, present, None
    except (sqlite3.Error, OSError, ValueError) as exc:
        yield None, set(), type(exc).__name__
    finally:
        if db is not None:
            db.close()


def _columns(db: sqlite3.Connection, table: str) -> set[str]:
    if not _IDENT_RE.fullmatch(table):
        return set()
    try:
        return {str(r[1]) for r in db.execute(
            f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _rows(db: sqlite3.Connection, query: str,
          params: tuple = ()) -> list[dict]:
    return [dict(r) for r in db.execute(query, params)]


def _cap_warnings(warnings: list[str]) -> tuple[list[str], int]:
    cleaned = [_clean_text(w, 300) for w in warnings]
    if len(cleaned) <= MAX_WARNINGS:
        return cleaned, 0
    return cleaned[:MAX_WARNINGS], len(cleaned) - MAX_WARNINGS


# ------------------------------------------------------------ 规则链分析
def analyze_rule_chains(rules: list[dict]) -> dict:
    """静态分析规则链图。rules 为规则 dict 列表。

    边：上游规则 -> rule_executed 下游（source_rule 指定名/id；
    通配下游记 wildcard，不展开成全连接边以免误报环，但单独
    警告其可能成环、靠运行时防环有界终止）。环用迭代 DFS
    检出并给出环路径；最长链按无环部分最长路径（节点数）
    估算，与运行时深度上限对照。节点数上限 MAX_CHAIN_NODES，
    超限截断并警告；字段一律清洗限长，损坏行不崩溃。
    """
    warnings: list[str] = []
    if not isinstance(rules, (list, tuple)):
        rules = []
        warnings.append("规则列表类型损坏，按空处理")
    total_rules = len(rules)
    truncated = total_rules > MAX_CHAIN_NODES
    if truncated:
        warnings.append(
            f"规则数 {total_rules} 超链分析节点上限 "
            f"{MAX_CHAIN_NODES}，仅分析前 {MAX_CHAIN_NODES} 条")
        rules = list(rules[:MAX_CHAIN_NODES])
    by_key: dict[str, dict] = {}
    nodes: dict[str, dict] = {}
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        rule_id = _clean_text(rule.get("rule_id"))
        if not rule_id:
            continue
        if rule_id in nodes:
            warnings.append(f"规则 id「{rule_id}」重复，仅取首条")
            continue
        entry = {
            "rule_id": rule_id,
            "name": _clean_text(rule.get("name")) or rule_id,
            "event_type": _clean_text(rule.get("event_type"), 64),
            "condition": rule.get("condition"),
            "enabled": rule.get("enabled") is True
            or (type(rule.get("enabled")) is int
                and rule.get("enabled") == 1),
        }
        nodes[rule_id] = entry
        by_key.setdefault(rule_id, entry)
        if entry["name"] in by_key \
                and by_key[entry["name"]] is not entry:
            warnings.append(
                f"规则名「{entry['name']}」重复，上游按名引用"
                "可能指向首条")
        else:
            by_key.setdefault(entry["name"], entry)
    edges: list[dict] = []
    adjacency: dict[str, list[str]] = defaultdict(list)
    chain_rules = 0
    for entry in nodes.values():
        if entry["event_type"] != "rule_executed":
            continue
        chain_rules += 1
        cond = entry["condition"]
        if not isinstance(cond, dict) or cond.get("__corrupt__"):
            warnings.append(
                f"规则「{entry['name']}」condition 损坏，"
                "链边按无效处理")
            edges.append({
                "from_rule_id": None, "from_name": "?",
                "to_rule_id": entry["rule_id"],
                "to_name": entry["name"], "status": "executed",
                "wildcard": False, "invalid": True,
                "enabled": entry["enabled"]})
            continue
        source_raw = cond.get("source_rule")
        source = _clean_text(source_raw, 120) \
            if source_raw is not None else None
        status = _clean_text(cond.get("status", "executed"), 64)
        invalid = status not in ("executed", "failed") or (
            source is not None
            and (not isinstance(source_raw, str)
                 or not 1 <= len(source_raw.strip()) <= 80))
        if invalid:
            warnings.append(
                f"规则「{entry['name']}」链条件不合规"
                f"（status={status or '?'}），tick 将拒绝执行")
        if source is None:
            edges.append({
                "from_rule_id": None, "from_name": "*（任意其他规则）",
                "to_rule_id": entry["rule_id"],
                "to_name": entry["name"], "status": status,
                "wildcard": True, "invalid": invalid,
                "enabled": entry["enabled"]})
            warnings.append(
                f"规则「{entry['name']}」通配上游，可能与任意"
                "规则成环，靠同链防重复/深度上限有界终止")
            continue
        upstream = by_key.get(source)
        if upstream is None:
            warnings.append(
                f"规则「{entry['name']}」上游「{source}」不存在，"
                "永不触发（上游删除/改名后须更新）")
            edges.append({
                "from_rule_id": None, "from_name": source,
                "to_rule_id": entry["rule_id"],
                "to_name": entry["name"], "status": status,
                "wildcard": False, "missing_upstream": True,
                "invalid": invalid, "enabled": entry["enabled"]})
            continue
        if upstream["rule_id"] == entry["rule_id"]:
            warnings.append(
                f"规则「{entry['name']}」上游指向自己，"
                "运行时自身永不触发自己")
            continue
        edges.append({
            "from_rule_id": upstream["rule_id"],
            "from_name": upstream["name"],
            "to_rule_id": entry["rule_id"],
            "to_name": entry["name"], "status": status,
            "wildcard": False, "invalid": invalid,
            "enabled": entry["enabled"]})
        if entry["rule_id"] not in adjacency[upstream["rule_id"]]:
            adjacency[upstream["rule_id"]].append(entry["rule_id"])
    names = {rid: e["name"] for rid, e in nodes.items()}
    cycles: list[list[str]] = []
    cycles_truncated = False
    state: dict[str, int] = {}  # 0 未访 1 在栈 2 完成
    memo: dict[str, int] = {}
    longest = 0
    for root in list(names):
        if state.get(root, 0) != 0:
            continue
        # 迭代 DFS：帧 = [节点, 下一子节点下标, 当前最长]
        stack: list[list] = [[root, 0, 1]]
        path: list[str] = [root]
        state[root] = 1
        while stack:
            frame = stack[-1]
            node, idx = frame[0], frame[1]
            children = adjacency.get(node, [])
            if idx < len(children):
                frame[1] += 1
                nxt = children[idx]
                if state.get(nxt) == 1:
                    pos = path.index(nxt)
                    cycle_nodes = path[pos:] + [nxt]
                    if len(cycle_nodes) > 21:
                        cycle = [names.get(n, n)
                                 for n in cycle_nodes[:20]]
                        cycle.append(
                            f"…（环共 {len(cycle_nodes) - 1} 节点）")
                    else:
                        cycle = [names.get(n, n)
                                 for n in cycle_nodes]
                    if cycle not in cycles:
                        if len(cycles) < 20:
                            cycles.append(cycle)
                        else:
                            cycles_truncated = True
                elif state.get(nxt, 0) == 0:
                    state[nxt] = 1
                    path.append(nxt)
                    stack.append([nxt, 0, 1])
                else:
                    frame[2] = max(frame[2], 1 + memo.get(nxt, 1))
                continue
            stack.pop()
            path.pop()
            state[node] = 2
            memo[node] = frame[2]
            longest = max(longest, frame[2])
            if stack:
                stack[-1][2] = max(stack[-1][2], 1 + frame[2])
    if cycles:
        warnings.append(
            f"检出 {len(cycles)} 个规则环"
            + ("（环列表已截断）" if cycles_truncated else "")
            + f"，运行时同链同规则只执行一次、深度上限 "
              f"{MAX_CHAIN_DEPTH}，不会无限循环")
    capped, warnings_truncated = _cap_warnings(warnings)
    return {
        "available": True,
        "total_rules": total_rules,
        "analyzed_rules": len(nodes),
        "truncated": truncated,
        "chain_rules": chain_rules,
        "edges": edges,
        "cycles": cycles,
        "has_cycle": bool(cycles),
        "longest_chain_nodes": longest if edges else 0,
        "max_chain_depth": MAX_CHAIN_DEPTH,
        "warnings": capped,
        "warnings_truncated": warnings_truncated,
        "note": "静态分析只读不改规则；链运行时仍过冷却/每日"
                "上限/动作白名单，链不构成授权。",
    }


def collect_rule_chains(data_dir: str | Path) -> dict:
    """从库只读收集规则并分析链；有界查询、损坏行降级。"""
    db_path = _db_path(data_dir)
    warnings: list[str] = []
    rules: list[dict] = []
    available = False
    with _readonly_db(db_path, ("automation_rules",)) as (
            db, present, error):
        if db is None:
            if error != "missing":
                warnings.append(
                    f"agent_state 库不可读（{error}），链分析为空")
        elif "automation_rules" not in present:
            warnings.append(
                "库存在但 automation_rules 表缺失，链分析为空"
                "（规则功能未初始化或库被替换）")
        else:
            try:
                rows = _rows(
                    db,
                    "SELECT substr(rule_id,1,121) AS rule_id, "
                    "substr(name,1,121) AS name, "
                    "substr(event_type,1,65) AS event_type, "
                    "substr(condition_json,1,?) AS condition_json, "
                    "length(condition_json) AS condition_len, "
                    "enabled FROM automation_rules "
                    "ORDER BY rowid LIMIT ?",
                    (MAX_CONDITION_JSON_CHARS + 1,
                     MAX_CHAIN_NODES + 1))
                available = True
            except sqlite3.Error as exc:
                rows = []
                warnings.append(
                    f"automation_rules 不可读（{type(exc).__name__}），"
                    "链分析为空")
            if len(rows) > MAX_CHAIN_NODES:
                warnings.append(
                    f"规则数超链分析节点上限 {MAX_CHAIN_NODES}，"
                    "已截断")
                rows = rows[:MAX_CHAIN_NODES]
            for row in rows:
                raw = row.get("condition_json")
                cond: Any = {"__corrupt__": True}
                if isinstance(raw, str) \
                        and _safe_int(row.get("condition_len")) \
                        <= MAX_CONDITION_JSON_CHARS:
                    try:
                        parsed = json.loads(raw or "{}")
                        if isinstance(parsed, dict):
                            cond = parsed
                    except (ValueError, RecursionError, TypeError):
                        pass
                rules.append({
                    "rule_id": row.get("rule_id"),
                    "name": row.get("name"),
                    "event_type": row.get("event_type"),
                    "condition": cond,
                    "enabled": row.get("enabled"),
                })
    result = analyze_rule_chains(rules)
    result["available"] = available
    merged, truncated_count = _cap_warnings(
        warnings + result["warnings"])
    result["warnings"] = merged
    result["warnings_truncated"] = (
        result["warnings_truncated"] + truncated_count)
    return result


def format_rule_chains(data: dict) -> str:
    edges = data.get("edges") or []
    if not edges:
        lines = ["尚无规则链（rule_executed 事件）。"
                 "添加：py tools\\rules.py add --name 备份后报告 "
                 "--event rule_executed --source-rule 每日备份 "
                 "--action generate_report"]
        for warning in (data.get("warnings") or [])[:20]:
            lines.append(f"⚠ {_clean_text(warning, 300)}")
        return "\n".join(lines)
    lines = [f"规则链 {_safe_int(data.get('chain_rules'))} 条下游规则、"
             f"{len(edges)} 条边、最长链 "
             f"{_safe_int(data.get('longest_chain_nodes'))} 节点"
             f"（运行时深度上限 "
             f"{_safe_int(data.get('max_chain_depth'))}）："]
    for edge in edges[:50]:
        if not isinstance(edge, dict):
            continue
        lines.append(
            f"- 「{_clean_text(edge.get('from_name'))}」"
            f"{_clean_text(edge.get('status'), 64)} → "
            f"「{_clean_text(edge.get('to_name'))}」"
            + ("（上游缺失）" if edge.get("missing_upstream") else "")
            + ("（定义无效，tick 将拒绝）" if edge.get("invalid")
               else "")
            + ("" if edge.get("enabled", True) else " [已禁用]"))
    if len(edges) > 50:
        lines.append(f"…另 {len(edges) - 50} 条边（--json 看全）")
    for cycle in (data.get("cycles") or [])[:20]:
        if isinstance(cycle, (list, tuple)):
            lines.append(
                "- 环：" + " → ".join(
                    _clean_text(n) for n in cycle[:25])
                + "（运行时有界终止）")
    for warning in (data.get("warnings") or [])[:20]:
        lines.append(f"⚠ {_clean_text(warning, 300)}")
    return "\n".join(lines)[:12000]


# ------------------------------------------------------------ 日历视图
def _tz_label(moment: datetime) -> str:
    offset = moment.utcoffset() or timedelta(0)
    minutes = int(offset.total_seconds()) // 60
    sign = "+" if minutes >= 0 else "-"
    minutes = abs(minutes)
    return f"UTC{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def _series_moments(first: datetime, step_seconds: int,
                    start: datetime, end: datetime, cap: int,
                    daily_limit: int | None = None
                    ) -> tuple[list[datetime], bool, int]:
    """等间隔序列在窗口内的发生时刻（算术跳步、有界）。

    返回 (时刻列表, 是否因 cap 截断, 被 daily_limit 封顶数)。
    daily_limit 封顶在生成时扣除，cap 只计保留的时刻。
    """
    if step_seconds <= 0 or cap <= 0:
        return [], cap <= 0 and first < end, 0
    cursor = first
    try:
        if cursor < start:
            steps = int((start - cursor).total_seconds()) \
                // step_seconds + 1
            cursor = cursor + timedelta(seconds=steps * step_seconds)
            if cursor - timedelta(seconds=step_seconds) >= start:
                cursor -= timedelta(seconds=step_seconds)
    except OverflowError:
        return [], True, 0
    out: list[datetime] = []
    per_day: Counter = Counter()
    capped = 0
    guard = 0
    while cursor < end:
        guard += 1
        if guard > 20000:  # 步数硬上限（窗口/最小间隔决定量级）
            return out, True, capped
        day = cursor.date()
        if daily_limit is not None and per_day[day] >= daily_limit:
            capped += 1
        else:
            if len(out) >= cap:
                return out, True, capped
            out.append(cursor)
            per_day[day] += 1
        try:
            cursor += timedelta(seconds=step_seconds)
        except OverflowError:
            break
    return out, False, capped


def _project_interval(due: datetime, step_seconds: int,
                      start: datetime, end: datetime,
                      moment: datetime, cap: int, enabled: bool,
                      daily_limit: int | None = None
                      ) -> tuple[list[datetime], bool, int]:
    """间隔投影：过期锚点只补跑一次，后续从当前时刻起算。

    tick 语义：到期执行一次后下次 = tick 时刻 + 间隔，错过
    的周期不逐个补齐。禁用项按名义相位投影（灰显参考）。
    """
    if not enabled or end <= moment or due >= moment:
        return _series_moments(due, step_seconds, start, end, cap,
                               daily_limit)
    # 已过期且启用：下一次补跑（到期时刻在窗口内则保留该
    # 时刻标 overdue，否则以当前时刻占位），后续从现在步进。
    out: list[datetime] = []
    per_day: Counter = Counter()
    capped = 0
    first = due if due >= start else moment
    if start <= first < end:
        if cap <= 0:
            return [], True, 0
        out.append(first)
        per_day[first.date()] += 1
    try:
        series_first = moment + timedelta(seconds=step_seconds)
    except OverflowError:
        return out, False, capped
    rest, trunc, rest_capped = _series_moments(
        series_first, step_seconds, start, end,
        cap - len(out), daily_limit)
    # daily_limit 须把补跑那次计入当日额度
    if daily_limit is not None and out:
        kept: list[datetime] = []
        for at in rest:
            if at.date() == out[0].date() \
                    and per_day[at.date()] >= daily_limit:
                capped += 1
                continue
            kept.append(at)
            per_day[at.date()] += 1
        rest = kept
    return out + rest, trunc, capped + rest_capped


def _project_daily(daily_at: str, start: datetime,
                   end: datetime) -> list[datetime]:
    match = _DAILY_RE.fullmatch(daily_at) \
        if isinstance(daily_at, str) else None
    if not match:
        return []
    moment_time = time(int(match.group(1)), int(match.group(2)))
    out = []
    day = start.date()
    while day <= end.date() and len(out) <= MAX_CALENDAR_DAYS:
        candidate = datetime.combine(day, moment_time,
                                     tzinfo=start.tzinfo)
        if start <= candidate < end:
            out.append(candidate)
        try:
            day += timedelta(days=1)
        except OverflowError:
            break
    return out


def _validate_job(job: dict) -> dict:
    """定时任务定义复验（与调度 tick 同口径的投影相关字段）。"""
    job_id = job.get("job_id")
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError("job_id 不合规")
    name = job.get("name")
    if not isinstance(name, str) or not name.strip() \
            or len(name) > MAX_TEXT_CHARS:
        raise ValueError("任务名不合规（须 1..120 字符文本）")
    if job.get("tool_id") not in READONLY_TOOL_IDS:
        raise ValueError(
            f"tool_id「{_clean_text(job.get('tool_id'), 64)}」"
            "不在只读白名单，tick 将拒绝执行")
    enabled = job.get("enabled")
    if type(enabled) is not int or enabled not in (0, 1):
        raise ValueError("enabled 须恰为 0/1")
    if _parse_stamp(job.get("next_run_at")) is None:
        raise ValueError("next_run_at 损坏")
    schedule_type = job.get("schedule_type")
    if schedule_type == "interval":
        interval = job.get("interval_seconds")
        if type(interval) is not int or not (
                JOB_INTERVAL_MIN <= interval <= JOB_INTERVAL_MAX):
            raise ValueError(
                f"interval_seconds 须为 {JOB_INTERVAL_MIN}.."
                f"{JOB_INTERVAL_MAX} 的整数")
        if job.get("daily_time") is not None:
            raise ValueError("interval 任务不应带 daily_time")
    elif schedule_type == "daily":
        daily = job.get("daily_time")
        if not isinstance(daily, str) or not _DAILY_RE.fullmatch(daily):
            raise ValueError("daily_time 须为 HH:MM（24 小时）")
        if job.get("interval_seconds") is not None:
            raise ValueError("daily 任务不应带 interval_seconds")
    else:
        raise ValueError(
            f"schedule_type「{_clean_text(schedule_type, 64)}」未知")
    return {"id": job_id, "name": _clean_text(name),
            "enabled": bool(enabled)}


def _validate_schedule_rule(rule: dict) -> tuple[dict, dict]:
    """定时规则定义复验（与规则 tick 同口径）。"""
    rule_id = rule.get("rule_id")
    if not isinstance(rule_id, str) or not rule_id.strip() \
            or len(rule_id) > MAX_TEXT_CHARS:
        raise ValueError("rule_id 不合规")
    name = rule.get("name")
    if not isinstance(name, str) or not name.strip() \
            or len(name) > MAX_TEXT_CHARS:
        raise ValueError("规则名不合规（须 1..120 字符文本）")
    if rule.get("action_type") not in ACTION_TYPES:
        raise ValueError(
            f"action「{_clean_text(rule.get('action_type'), 64)}」"
            "不在动作白名单，tick 将拒绝执行")
    enabled = rule.get("enabled")
    if type(enabled) is not int or enabled not in (0, 1):
        raise ValueError("enabled 须恰为 0/1")
    cooldown = rule.get("cooldown_seconds")
    if type(cooldown) is not int \
            or not COOLDOWN_MIN <= cooldown <= COOLDOWN_MAX:
        raise ValueError(
            f"cooldown_seconds 须为 {COOLDOWN_MIN}.."
            f"{COOLDOWN_MAX} 的整数")
    daily_limit = rule.get("daily_limit")
    if type(daily_limit) is not int or not (
            DAILY_LIMIT_MIN <= daily_limit <= DAILY_LIMIT_MAX):
        raise ValueError(
            f"daily_limit 须为 {DAILY_LIMIT_MIN}.."
            f"{DAILY_LIMIT_MAX} 的整数")
    raw = rule.get("condition_json")
    if not isinstance(raw, str) \
            or _safe_int(rule.get("condition_len")) \
            > MAX_CONDITION_JSON_CHARS:
        raise ValueError(
            f"condition_json 损坏或超 {MAX_CONDITION_JSON_CHARS} 字符")
    try:
        cond = json.loads(raw or "{}")
    except (ValueError, RecursionError, TypeError):
        raise ValueError("condition_json 不是合法 JSON") from None
    try:
        cond = validate_condition("schedule", cond)
    except (RuleError, TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"schedule 条件不合规：{exc}") from None
    baseline = rule.get("enabled_since") or rule.get("created_at")
    if _parse_stamp(baseline) is None:
        raise ValueError(
            "时间基线损坏（enabled_since/created_at），"
            "tick 将拒绝评估")
    return ({"id": rule_id, "name": _clean_text(name),
             "enabled": bool(enabled), "cooldown": cooldown,
             "daily_limit": daily_limit}, cond)


def build_schedule_calendar(data_dir: str | Path, *,
                            start: datetime | None = None,
                            days: int = 7,
                            now: datetime | None = None) -> dict:
    """定时任务+定时规则未来 days 天日历投影（只读、有界）。

    定义先复验后投影：不合规进 invalid_sources 并警告，不
    冒充启用。规则次数按有效间隔 max(interval, cooldown)
    与 daily_limit 封顶；过期锚点只投影下一次补跑+后续。
    禁用项保留并标 enabled=False（视图灰显）。
    """
    if type(days) is not int or not 1 <= days <= MAX_CALENDAR_DAYS:
        raise ValueError(
            f"days 须为 1..{MAX_CALENDAR_DAYS} 的整数")
    moment = _aware(now)
    window_start = _aware(start) if start is not None else \
        datetime.combine(moment.date(), time.min,
                         tzinfo=moment.tzinfo)
    try:
        window_end = window_start + timedelta(days=days)
    except OverflowError:
        raise ValueError("投影窗口超出可表示日期范围") from None
    db_path = _db_path(data_dir)
    warnings: list[str] = []
    entries: list[dict] = []
    invalid_sources: list[dict] = []
    invalid_count = 0
    truncated = False
    limit_capped_sources = 0
    budget_warned = False
    available = False
    db_present = db_path.is_file()
    tz_label = _tz_label(window_start)

    def note_invalid(source_type: str, source_id: Any, name: Any,
                     reason: str) -> None:
        nonlocal invalid_count
        invalid_count += 1
        label = _clean_text(name) or _clean_text(source_id) or "?"
        warnings.append(
            f"{'定时任务' if source_type == 'scheduled_job' else '定时规则'}"
            f"「{label}」定义无效，未投影：{_clean_text(reason, 200)}")
        if len(invalid_sources) < MAX_INVALID_SOURCES:
            invalid_sources.append({
                "source_type": source_type,
                "source_id": _clean_text(source_id),
                "name": label,
                "reason": _clean_text(reason, 200),
                "invalid": True})

    def add_entries(source_type: str, source_id: str, name: str,
                    schedule: str, enabled: bool, detail: str,
                    moments: list[datetime], source_truncated: bool):
        nonlocal truncated
        if source_truncated:
            truncated = True
            warnings.append(
                f"「{name}」发生次数超投影预算"
                f"（单源 {MAX_OCCURRENCES_PER_SOURCE}/总量 "
                f"{MAX_OCCURRENCES_TOTAL}），已截断投影")
        for at in moments:
            if len(entries) >= MAX_OCCURRENCES_TOTAL:
                truncated = True
                return
            entries.append({
                "at": at.isoformat(),
                "date": at.date().isoformat(),
                "time": at.strftime("%H:%M"),
                "source_type": source_type,
                "source_id": _clean_text(source_id),
                "name": _clean_text(name),
                "schedule": _clean_text(schedule),
                "enabled": enabled,
                "detail": _clean_text(detail),
                "overdue": bool(enabled and at < moment),
            })

    def budget_cap() -> int:
        nonlocal truncated, budget_warned
        remaining = MAX_OCCURRENCES_TOTAL - len(entries)
        if remaining <= 0:
            truncated = True
            if not budget_warned:
                budget_warned = True
                warnings.append(
                    f"投影总量达上限 {MAX_OCCURRENCES_TOTAL}，"
                    "后续源不再投影")
            return 0
        return min(MAX_OCCURRENCES_PER_SOURCE, remaining)

    jobs: list[dict] = []
    rules: list[dict] = []
    with _readonly_db(db_path, ("scheduled_jobs",
                                "automation_rules")) as (
            db, present, error):
        if db is None:
            if error != "missing":
                warnings.append(
                    f"agent_state 库不可读（{error}），日历为空")
        else:
            if not present:
                warnings.append(
                    "库存在但 scheduled_jobs/automation_rules "
                    "表皆缺失，日历为空（功能未初始化或库被替换）")
            if "scheduled_jobs" in present:
                try:
                    jobs = _rows(
                        db,
                        "SELECT substr(job_id,1,121) AS job_id, "
                        "substr(name,1,121) AS name, "
                        "substr(schedule_type,1,33) AS schedule_type, "
                        "interval_seconds, "
                        "substr(daily_time,1,33) AS daily_time, "
                        "substr(tool_id,1,121) AS tool_id, enabled, "
                        "substr(next_run_at,1,65) AS next_run_at "
                        "FROM scheduled_jobs ORDER BY rowid LIMIT ?",
                        (MAX_CALENDAR_SOURCES + 1,))
                    available = True
                except sqlite3.Error as exc:
                    warnings.append(
                        "scheduled_jobs 不可读"
                        f"（{type(exc).__name__}），定时任务未投影")
            elif present:
                warnings.append(
                    "scheduled_jobs 表缺失，定时任务未投影")
            if "automation_rules" in present:
                try:
                    since_expr = (
                        "substr(enabled_since,1,65)"
                        if "enabled_since" in _columns(
                            db, "automation_rules") else "NULL")
                    rules = _rows(
                        db,
                        "SELECT substr(rule_id,1,121) AS rule_id, "
                        "substr(name,1,121) AS name, "
                        "substr(condition_json,1,?) AS condition_json, "
                        "length(condition_json) AS condition_len, "
                        "substr(action_type,1,65) AS action_type, "
                        "enabled, cooldown_seconds, daily_limit, "
                        "substr(created_at,1,65) AS created_at, "
                        f"{since_expr} AS enabled_since, "
                        "substr(last_triggered_at,1,65) "
                        "AS last_triggered_at "
                        "FROM automation_rules "
                        "WHERE event_type='schedule' "
                        "ORDER BY rowid LIMIT ?",
                        (MAX_CONDITION_JSON_CHARS + 1,
                         MAX_CALENDAR_SOURCES + 1))
                    available = True
                except sqlite3.Error as exc:
                    warnings.append(
                        "automation_rules 不可读"
                        f"（{type(exc).__name__}），定时规则未投影")
            elif present:
                warnings.append(
                    "automation_rules 表缺失，定时规则未投影")

    # 源数量上限：两类各先取一半预算，余量互补，超限截断警告。
    total_sources = len(jobs) + len(rules)
    if total_sources > MAX_CALENDAR_SOURCES:
        truncated = True
        warnings.append(
            f"日历源数量至少 {total_sources} 超上限 "
            f"{MAX_CALENDAR_SOURCES}，已截断（按入库顺序取舍）")
        half = MAX_CALENDAR_SOURCES // 2
        jobs_take = min(len(jobs), max(half, MAX_CALENDAR_SOURCES
                                       - len(rules)))
        rules_take = min(len(rules),
                         MAX_CALENDAR_SOURCES - jobs_take)
        jobs, rules = jobs[:jobs_take], rules[:rules_take]

    for job in jobs:
        try:
            meta = _validate_job(job)
            cap = budget_cap()
            if job["schedule_type"] == "daily":
                moments = _project_daily(
                    job["daily_time"], window_start, window_end)
                next_run = _parse_stamp(job["next_run_at"])
                assert next_run is not None
                if meta["enabled"] and next_run > moment:
                    moments = [m for m in moments
                               if m >= next_run.astimezone(
                                   window_start.tzinfo)]
                elif meta["enabled"]:
                    # 已过期：只补跑今天一次+后续，不虚构过去日子
                    today = moment.astimezone(
                        window_start.tzinfo).date()
                    moments = [m for m in moments
                               if m.date() >= today]
                trunc = len(moments) > cap
                moments = moments[:cap]
                schedule = (f"每日 {job['daily_time']}"
                            f"（窗口时区 {tz_label}）")
            else:
                anchor = _parse_stamp(job["next_run_at"])
                assert anchor is not None
                moments, trunc, _ = _project_interval(
                    anchor.astimezone(window_start.tzinfo),
                    job["interval_seconds"], window_start, window_end,
                    moment, cap, meta["enabled"])
                schedule = f"每 {job['interval_seconds']} 秒"
        except (ValueError, TypeError, KeyError,
                OverflowError) as exc:
            note_invalid("scheduled_job", job.get("job_id"),
                         job.get("name"), str(exc))
            continue
        add_entries("scheduled_job", meta["id"], meta["name"],
                    schedule, meta["enabled"],
                    f"工具 {job['tool_id']}", moments, trunc)

    for rule in rules:
        try:
            meta, cond = _validate_schedule_rule(rule)
            cap = budget_cap()
            cooldown = meta["cooldown"]
            daily_limit = meta["daily_limit"]
            last = _parse_stamp(rule.get("last_triggered_at"))
            if "daily_at" in cond:
                moments = _project_daily(
                    cond["daily_at"], window_start, window_end)
                if meta["enabled"]:
                    kept, prev = [], last
                    capped_here = False
                    for at in moments:
                        if prev is not None and at > prev and (
                                at - prev).total_seconds() < cooldown:
                            capped_here = True
                            continue
                        kept.append(at)
                        if prev is None or at > prev:
                            prev = at
                    moments = kept
                    if capped_here:
                        limit_capped_sources += 1
                trunc = len(moments) > cap
                moments = moments[:cap]
                schedule = (f"每日 {cond['daily_at']}"
                            f"（窗口时区 {tz_label}）")
                detail = (f"动作 {rule['action_type']}，冷却 "
                          f"{cooldown} 秒，每日上限 {daily_limit}")
            else:
                interval = cond["interval_seconds"]
                effective = max(interval, cooldown)
                base = last or _parse_stamp(rule.get("created_at"))
                if base is None:
                    raise ValueError("锚点时刻损坏")
                try:
                    due = base + timedelta(seconds=interval)
                    if last is not None:
                        due = max(due, last + timedelta(
                            seconds=cooldown))
                except OverflowError:
                    raise ValueError("锚点时刻超出范围") from None
                moments, trunc, capped = _project_interval(
                    due.astimezone(window_start.tzinfo), effective,
                    window_start, window_end, moment, cap,
                    meta["enabled"], daily_limit=daily_limit)
                if capped:
                    limit_capped_sources += 1
                schedule = f"每 {interval} 秒"
                detail = (f"动作 {rule['action_type']}，有效间隔 "
                          f"{effective} 秒（定时 {interval}/冷却 "
                          f"{cooldown} 取大），每日上限 "
                          f"{daily_limit} 封顶")
        except (ValueError, TypeError, KeyError,
                OverflowError) as exc:
            note_invalid("automation_rule", rule.get("rule_id"),
                         rule.get("name"), str(exc))
            continue
        add_entries("automation_rule", meta["id"], meta["name"],
                    schedule, meta["enabled"], detail, moments, trunc)

    entries.sort(key=lambda e: (e["at"], e["source_type"],
                                e["source_id"]))
    by_date: dict[str, list[dict]] = defaultdict(list)
    for entry in entries:
        by_date[entry["date"]].append(entry)
    day_views = []
    for offset in range(days):
        day = (window_start + timedelta(days=offset)).date()
        items = by_date.get(day.isoformat(), [])
        day_views.append({
            "date": day.isoformat(),
            "weekday": day.weekday(),  # 0=周一
            "count": len(items),
            "enabled_count": sum(1 for e in items if e["enabled"]),
            "entries": items,
        })
    moment_key = moment.astimezone(window_start.tzinfo).isoformat()
    upcoming = [e for e in entries
                if e["enabled"] and e["at"] >= moment_key]
    capped_warnings, warnings_truncated = _cap_warnings(warnings)
    return {
        "available": available,
        "db_present": db_present,
        "start": window_start.isoformat(),
        "end": window_end.isoformat(),
        "days": days,
        "timezone": tz_label,
        "total_entries": len(entries),
        "enabled_entries": sum(1 for e in entries if e["enabled"]),
        "truncated": truncated,
        "invalid_count": invalid_count,
        "invalid_sources": invalid_sources,
        "limit_capped_sources": limit_capped_sources,
        "next_upcoming": upcoming[0] if upcoming else None,
        "day_views": day_views,
        "warnings": capped_warnings,
        "warnings_truncated": warnings_truncated,
        "note": "投影按当前定义推算并经 tick 同口径复验，实际"
                "执行取决于 tick 是否被周期调用；禁用项不会执行，"
                "无效定义不投影；规则次数已按冷却/每日上限封顶，"
                "过期锚点只补跑一次；daily 按窗口时区，"
                "naive 时间戳按 UTC。",
    }


_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def format_schedule_calendar(data: dict) -> str:
    lines = [f"定时日历 {_clean_text(data.get('start'), 10)} 起 "
             f"{_safe_int(data.get('days'))} 天，共 "
             f"{_safe_int(data.get('total_entries'))} 次"
             f"（启用 {_safe_int(data.get('enabled_entries'))}）"
             + ("，投影已截断" if data.get("truncated") else "")
             + (f"，无效定义 {_safe_int(data.get('invalid_count'))} 个"
                if data.get("invalid_count") else "")
             + "："]
    for view in (data.get("day_views") or [])[:MAX_CALENDAR_DAYS]:
        if not isinstance(view, dict):
            continue
        weekday = view.get("weekday")
        weekday = weekday if type(weekday) is int \
            and 0 <= weekday <= 6 else 0
        lines.append(
            f"{_clean_text(view.get('date'), 10)} "
            f"{_WEEKDAYS[weekday]}"
            f"（{_safe_int(view.get('count'))} 次）")
        entries = view.get("entries") or []
        for entry in entries[:20]:
            if not isinstance(entry, dict):
                continue
            state = "" if entry.get("enabled") else " [已禁用]"
            overdue = " [已过期待补跑]" if entry.get("overdue") else ""
            kind = "任务" if entry.get("source_type") \
                == "scheduled_job" else "规则"
            lines.append(
                f"  {_clean_text(entry.get('time'), 5)} [{kind}] "
                f"{_clean_text(entry.get('name'))}"
                f"（{_clean_text(entry.get('schedule'))}，"
                f"{_clean_text(entry.get('detail'))}）"
                f"{state}{overdue}")
        if len(entries) > 20:
            lines.append(f"  …另 {len(entries) - 20} 次（--json 看全）")
    for invalid in (data.get("invalid_sources") or [])[:20]:
        if isinstance(invalid, dict):
            lines.append(
                f"✖ 无效定义「{_clean_text(invalid.get('name'))}」："
                f"{_clean_text(invalid.get('reason'), 200)}")
    for warning in (data.get("warnings") or [])[:20]:
        lines.append(f"⚠ {_clean_text(warning, 300)}")
    lines.append(_clean_text(data.get("note"), 300))
    return "\n".join(lines)[:16000]


# ------------------------------------------------------------ 效果评估
def _validate_manual_minutes(overrides: dict | None) -> dict:
    minutes = dict(DEFAULT_MANUAL_MINUTES)
    if overrides is None:
        return minutes
    if not isinstance(overrides, dict):
        raise ValueError("manual_minutes 须为对象")
    for key, value in overrides.items():
        if key not in minutes:
            raise ValueError(f"未知动作类型：{key}")
        if type(value) not in (int, float) \
                or value != value or not 0 <= value <= 480:
            raise ValueError(f"{key} 人工耗时须为 0..480 分钟")
        minutes[key] = value
    return minutes


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def evaluate_automation_effectiveness(
        data_dir: str | Path, *, days: int = 30,
        now: datetime | None = None,
        manual_minutes: dict | None = None) -> dict:
    """近 days 天自动化效果评估（只读，SQL 聚合有界）。

    规则尝试 = executed（白名单动作）+ failed +
    rejected_invalid + detect_failed + 未知状态 + 非法动作
    executed；成功率 = executed/尝试。跳过（skipped_*）不进
    分母但全量披露。定时终态非 completed（failed/blocked/
    error/其他）算失败，running 单列、超 1 小时疑似卡死警告。
    节省时间 = 成功人工耗时假设 - 全部失败类处理耗时。
    同 (rule_id,event_key,status) 重复记录去重后计数并披露。
    """
    if type(days) is not int \
            or not 1 <= days <= MAX_EFFECTIVENESS_DAYS:
        raise ValueError(
            f"days 须为 1..{MAX_EFFECTIVENESS_DAYS} 的整数")
    minutes = _validate_manual_minutes(manual_minutes)
    moment = _aware(now)
    since = moment - timedelta(days=days)
    db_path = _db_path(data_dir)
    warnings: list[str] = []
    degraded = False
    available = False
    db_present = db_path.is_file()
    since_iso, until_iso = since.isoformat(), moment.isoformat()
    offset_minutes = int(
        (moment.utcoffset() or timedelta(0)).total_seconds()) // 60
    day_modifier = f"{offset_minutes:+d} minutes"

    rule_agg: dict[str, Any] = {}
    per_rule: list[dict] = []
    per_rule_total = 0
    per_action: list[dict] = []
    executions_by_day: dict[str, dict] = {}
    skipped_breakdown: dict[str, int] = {}
    unknown_statuses: dict[str, int] = {}
    duplicate_executions = 0
    invalid_timestamps = 0
    job_agg: dict[str, Any] = {}

    with _readonly_db(db_path, ("rule_executions", "scheduled_runs",
                                "automation_rules")) as (
            db, present, error):
        if db is None:
            if error != "missing":
                warnings.append(
                    f"agent_state 库不可读（{error}），效果评估为空")
                degraded = True
        else:
            if not ({"rule_executions", "scheduled_runs"} & present):
                warnings.append(
                    "库存在但 rule_executions/scheduled_runs "
                    "表皆缺失，效果评估为空"
                    "（功能未初始化或库被替换）")
            # ---- 规则执行聚合
            if "rule_executions" in present:
                try:
                    rule_agg, per_rule, per_rule_total, per_action, \
                        executions_by_day, skipped_breakdown, \
                        unknown_statuses, duplicate_executions, \
                        invalid_timestamps = _effectiveness_rules(
                            db, present, since_iso, until_iso,
                            day_modifier, warnings)
                    available = True
                except sqlite3.Error as exc:
                    degraded = True
                    warnings.append(
                        "rule_executions 聚合失败"
                        f"（{type(exc).__name__}），规则效果降级为空，"
                        "不作成功率结论")
            elif present:
                warnings.append(
                    "rule_executions 表缺失，规则效果为空")
            # ---- 定时运行聚合
            if "scheduled_runs" in present:
                try:
                    job_agg = _effectiveness_jobs(
                        db, since_iso, until_iso, moment)
                    available = True
                except sqlite3.Error as exc:
                    degraded = True
                    warnings.append(
                        "scheduled_runs 聚合失败"
                        f"（{type(exc).__name__}），定时效果降级为空，"
                        "不作成功率结论")
            elif present:
                warnings.append(
                    "scheduled_runs 表缺失，定时效果为空")

    executed = _safe_int(rule_agg.get("executed"))
    failed = _safe_int(rule_agg.get("failed"))
    rejected = _safe_int(rule_agg.get("rejected_invalid"))
    detect_failed = _safe_int(rule_agg.get("detect_failed"))
    unknown = _safe_int(rule_agg.get("unknown_status"))
    unknown_outcome = _safe_int(rule_agg.get("unknown_outcome"))
    pending = _safe_int(rule_agg.get("pending_total"))
    pending_stale = _safe_int(rule_agg.get("pending_stale"))
    pending_approval = _safe_int(rule_agg.get("pending_approval"))
    invalid_action = _safe_int(rule_agg.get("executed_invalid_action"))
    attempts = executed + failed + rejected + detect_failed \
        + unknown + unknown_outcome + invalid_action
    skipped_total = _safe_int(rule_agg.get("skipped_total"))

    job_completed = _safe_int(job_agg.get("completed"))
    job_failed = _safe_int(job_agg.get("failed"))
    job_blocked = _safe_int(job_agg.get("blocked"))
    job_error = _safe_int(job_agg.get("error"))
    job_other = _safe_int(job_agg.get("other_terminal"))
    job_failed_like = job_failed + job_blocked + job_error + job_other
    job_terminal = job_completed + job_failed_like
    job_running = _safe_int(job_agg.get("running"))
    job_running_stale = _safe_int(job_agg.get("running_stale"))

    if rejected or detect_failed:
        warnings.append(
            f"窗口内 rejected_invalid {rejected} 次、"
            f"detect_failed {detect_failed} 次，已计入成功率"
            "分母与失败处理成本")
    if unknown or unknown_statuses:
        warnings.append(
            f"窗口内未知规则状态 {unknown} 次"
            f"（{unknown_statuses or '明细截断'}），按失败计入分母")
    if invalid_action:
        warnings.append(
            f"窗口内非法动作 executed {invalid_action} 次"
            "（动作不在白名单），不计成功、计入分母与成本")
    if duplicate_executions:
        warnings.append(
            f"窗口内重复执行记录 {duplicate_executions} 条"
            "（同 rule/event_key/status），已去重后计数")
    if invalid_timestamps:
        warnings.append(
            f"rule_executions 含时间戳损坏行 {invalid_timestamps} 条"
            "（全表口径），未计入窗口统计")
    invalid_depth = _safe_int(rule_agg.get("invalid_chain_depth"))
    if invalid_depth:
        warnings.append(
            f"窗口内 chain_depth 不合规 {invalid_depth} 条"
            f"（须 0..{MAX_CHAIN_DEPTH} 整数），已排除出最深统计")
    if pending_stale:
        warnings.append(
            f"规则 pending 认领疑似崩溃遗留 {pending_stale} 个"
            f"（超 {RUNNING_STALE_SECONDS // 60} 分钟，最早 "
            f"{_clean_text(rule_agg.get('oldest_pending'), 32)}），"
            "结果未知不自动重跑，未计入成功率分母，须人工核查")
    elif pending:
        warnings.append(
            f"规则 pending 认领 {pending} 个（进行中，"
            "未计入成功率分母）")
    if pending_approval:
        warnings.append(
            f"窗口内 pending_approval {pending_approval} 次"
            "（等待人工审批，未计入成功率分母）")
    if unknown_outcome:
        warnings.append(
            f"窗口内 unknown 结果未知 {unknown_outcome} 次，"
            "按失败计入分母与成本，不自动重跑")
    if job_running_stale:
        warnings.append(
            f"定时任务 running 疑似卡死 {job_running_stale} 个"
            f"（运行超 {RUNNING_STALE_SECONDS // 60} 分钟，"
            f"最早开始 {_clean_text(job_agg.get('oldest_running'), 32)}），"
            "未计入成功率分母，须人工核查")
    elif job_running:
        warnings.append(
            f"定时任务 running {job_running} 个（进行中，"
            "未计入成功率分母）")
    if len(per_rule) < per_rule_total:
        warnings.append(
            f"per_rule 明细截断：共 {per_rule_total} 条规则有记录，"
            f"仅列尝试次数前 {len(per_rule)} 条")

    gross_saved = sum(
        _safe_int(rule_agg.get(f"executed_{action}"))
        * float(minutes[action])
        for action in ACTION_TYPES)
    gross_saved += job_completed * float(minutes["scheduled_job"])
    failure_count = (failed + rejected + detect_failed + unknown
                     + unknown_outcome + invalid_action
                     + job_failed_like)
    failure_cost = failure_count * FAILURE_HANDLING_MINUTES
    net_saved = gross_saved - failure_cost

    if degraded:
        status = "degraded"
    elif attempts or job_terminal or job_running or skipped_total \
            or pending or pending_approval:
        status = "ok"
    else:
        status = "insufficient_data"
    capped_warnings, warnings_truncated = _cap_warnings(warnings)
    return {
        "available": available,
        "db_present": db_present,
        "degraded": degraded,
        "window_days": days,
        "since": since_iso,
        "until": until_iso,
        "timezone": _tz_label(moment),
        "status": status,
        "rules": {
            "triggers": attempts,
            "attempts": attempts,
            "executed": executed,
            "failed": failed,
            "rejected_invalid": rejected,
            "detect_failed": detect_failed,
            "unknown_status": unknown,
            "unknown_outcome": unknown_outcome,
            "pending": pending,
            "pending_stale": pending_stale,
            "oldest_pending": _clean_text(
                rule_agg.get("oldest_pending"), 64) or None,
            "pending_approval": pending_approval,
            "unknown_statuses": unknown_statuses,
            "executed_invalid_action": invalid_action,
            "success_rate": None if degraded
            else _rate(executed, attempts),
            "denominator_note": "成功率分母=executed+failed+"
            "rejected_invalid+detect_failed+unknown+未知状态+"
            "非法动作executed；skipped/pending/pending_approval "
            "不进分母但全量披露",
            "skipped": skipped_breakdown,
            "skipped_total": skipped_total,
            "duplicate_executions": duplicate_executions,
            "invalid_timestamps": invalid_timestamps,
            "per_rule": per_rule,
            "per_rule_total": per_rule_total,
            "per_rule_truncated": len(per_rule) < per_rule_total,
            "per_action": per_action,
            "executions_by_day": executions_by_day,
            "executions_per_day": {
                day: counts["attempts"]
                for day, counts in executions_by_day.items()},
            "executions_per_day_note": "每日期尝试次数"
            "（不含 skipped），分列见 executions_by_day；"
            f"按评估时刻时区 {_tz_label(moment)} 分日",
        },
        "chains": {
            "chains": _safe_int(rule_agg.get("chains")),
            "chained_executions": _safe_int(
                rule_agg.get("chained_executions")),
            "max_depth": _safe_int(rule_agg.get("max_depth")),
            "invalid_chain_depth": invalid_depth,
            "skipped_chain_cycle": skipped_breakdown.get(
                "skipped_chain_cycle", 0),
            "skipped_chain_depth": skipped_breakdown.get(
                "skipped_chain_depth", 0),
        },
        "scheduled_jobs": {
            "runs": _safe_int(job_agg.get("runs")),
            "completed": job_completed,
            "failed": job_failed,
            "blocked": job_blocked,
            "error": job_error,
            "other_terminal": job_other,
            "failed_like": job_failed_like,
            "terminal": job_terminal,
            "running": job_running,
            "running_in_window": _safe_int(
                job_agg.get("running_in_window")),
            "running_stale": job_running_stale,
            "oldest_running": _clean_text(
                job_agg.get("oldest_running"), 64) or None,
            "success_rate": None if degraded
            else _rate(job_completed, job_terminal),
            "denominator_note": "成功率分母=completed+failed+"
            "blocked+error+其他终态；running 单列不进分母",
        },
        "time_saved_estimate": {
            "estimate": True,
            "gross_minutes": round(gross_saved, 1),
            "failure_handling_minutes": failure_cost,
            "failure_count": failure_count,
            "net_minutes": round(net_saved, 1),
            "net_hours": round(net_saved / 60, 2),
            "assumptions_manual_minutes": minutes,
            "failure_handling_minutes_each": FAILURE_HANDLING_MINUTES,
            "note": "按假设人工耗时估算（仅白名单动作成功与定时"
                    "completed 计毛节省；failed/rejected_invalid/"
                    "detect_failed/未知/非法动作/定时非 completed "
                    "终态均扣处理耗时），不是实测；假设可经 "
                    "manual_minutes 覆盖。",
        },
        "warnings": capped_warnings,
        "warnings_truncated": warnings_truncated,
    }


def _effectiveness_rules(db: sqlite3.Connection, present: set[str],
                         since_iso: str, until_iso: str,
                         day_modifier: str,
                         warnings: list[str]) -> tuple:
    """规则执行 SQL 聚合（窗口过滤+去重+LIMIT，不全表加载）。"""
    cols = _columns(db, "rule_executions")
    required = {"rule_id", "at", "action_type", "status"}
    if not required <= cols:
        raise sqlite3.OperationalError(
            f"rule_executions 缺列 {sorted(required - cols)}")
    has_event_key = "event_key" in cols
    has_chain = {"chain_id", "chain_depth"} <= cols
    if not has_chain:
        warnings.append("旧库无规则链列，链统计按 0 计")
    if not has_event_key:
        warnings.append("旧库无 event_key 列，重复记录无法去重")
    window = ("typeof(e.at)='text' AND length(e.at)<=64 AND "
              "julianday(e.at) BETWEEN julianday(?) AND julianday(?)")
    raw = _rows(
        db,
        "SELECT SUM(CASE WHEN typeof(at)='text' AND length(at)<=64 "
        "AND julianday(at) BETWEEN julianday(?) AND julianday(?) "
        "THEN 1 ELSE 0 END) AS in_window, "
        "SUM(CASE WHEN typeof(at)<>'text' OR length(at)>64 "
        "OR julianday(at) IS NULL THEN 1 ELSE 0 END) AS invalid_at "
        "FROM rule_executions",
        (since_iso, until_iso))[0]
    raw_in_window = _safe_int(raw.get("in_window"))
    invalid_timestamps = _safe_int(raw.get("invalid_at"))
    chain_id_expr = "substr(e.chain_id,1,128)" if has_chain else "NULL"
    depth_expr = "e.chain_depth" if has_chain else "0"
    dedup = ""
    rn_filter = ""
    if has_event_key:
        dedup = (", ROW_NUMBER() OVER (PARTITION BY "
                 "substr(e.rule_id,1,128), "
                 "substr(e.event_key,1,256), "
                 "substr(e.status,1,64) ORDER BY e.rowid) AS rn")
        rn_filter = " WHERE rn=1"
    cte = (
        "WITH deduped AS (SELECT substr(e.rule_id,1,128) AS rule_id, "
        "substr(e.at,1,64) AS at, "
        "substr(e.action_type,1,64) AS action_type, "
        "substr(e.status,1,64) AS status, "
        f"{chain_id_expr} AS chain_id, {depth_expr} AS chain_depth"
        f"{dedup} FROM rule_executions e WHERE {window}) "
        f"SELECT * FROM deduped{rn_filter}")
    # cte 作为子查询复用：各聚合在其上再聚合。
    base = f"({cte})"
    params = (since_iso, until_iso)
    actions_sql = ",".join(f"'{a}'" for a in ACTION_TYPES)
    known_sql = ",".join(f"'{s}'" for s in _KNOWN_RULE_STATUSES)
    agg = _rows(db, f"""
        SELECT COUNT(*) AS total,
          SUM(status='executed' AND action_type IN ({actions_sql}))
            AS executed,
          SUM(status='executed'
              AND action_type='enqueue_task') AS executed_enqueue_task,
          SUM(status='executed'
              AND action_type='generate_report')
            AS executed_generate_report,
          SUM(status='executed'
              AND action_type='create_backup') AS executed_create_backup,
          SUM(status='executed'
              AND action_type='notify_alert') AS executed_notify_alert,
          SUM(status='executed' AND action_type NOT IN ({actions_sql}))
            AS executed_invalid_action,
          SUM(status='failed') AS failed,
          SUM(status='rejected_invalid') AS rejected_invalid,
          SUM(status='detect_failed') AS detect_failed,
          SUM(status='pending') AS pending,
          SUM(status='pending_approval') AS pending_approval,
          SUM(status='unknown') AS unknown_outcome,
          SUM(status LIKE 'skipped%') AS skipped_total,
          SUM(status NOT IN ({known_sql})
              AND status NOT LIKE 'skipped%') AS unknown_status,
          COUNT(DISTINCT rule_id) AS distinct_rules,
          COUNT(DISTINCT CASE WHEN status IN ('executed','failed')
              AND chain_id IS NOT NULL AND chain_id<>''
              THEN chain_id END) AS chains,
          SUM(status IN ('executed','failed')
              AND typeof(chain_depth)='integer'
              AND chain_depth BETWEEN 1 AND {MAX_CHAIN_DEPTH})
            AS chained_executions,
          MAX(CASE WHEN typeof(chain_depth)='integer'
              AND chain_depth BETWEEN 0 AND {MAX_CHAIN_DEPTH}
              THEN chain_depth END) AS max_depth,
          SUM(typeof(chain_depth)<>'integer'
              OR chain_depth<0 OR chain_depth>{MAX_CHAIN_DEPTH})
            AS invalid_chain_depth
        FROM {base}""", params)[0]
    duplicate_executions = max(
        0, raw_in_window - _safe_int(agg.get("total")))
    # pending 认领不论是否在窗口内都须披露（疑似崩溃遗留）。
    stale_before = (datetime.fromisoformat(until_iso)
                    - timedelta(seconds=RUNNING_STALE_SECONDS)
                    ).isoformat()
    pending_row = _rows(db, """
        SELECT SUM(status='pending'
                   AND julianday(at)<=julianday(?)) AS pending_total,
               SUM(status='pending'
                   AND julianday(at)<julianday(?)) AS pending_stale,
               MIN(CASE WHEN status='pending'
                        THEN substr(at,1,64) END) AS oldest_pending
        FROM rule_executions
        WHERE typeof(at)='text' AND length(at)<=64""",
        (until_iso, stale_before))[0]
    agg.update(pending_row)

    skipped_rows = _rows(db, f"""
        SELECT status, COUNT(*) AS n FROM {base}
        WHERE status LIKE 'skipped%' GROUP BY status
        ORDER BY n DESC, status LIMIT 21""", params)
    skipped_breakdown = {
        _clean_text(r["status"], 64): _safe_int(r["n"])
        for r in skipped_rows[:20]}
    if len(skipped_rows) > 20:
        warnings.append("skipped 状态种类超 20，明细已截断"
                        "（总数仍准确）")
    unknown_rows = _rows(db, f"""
        SELECT status, COUNT(*) AS n FROM {base}
        WHERE status NOT IN ({known_sql})
          AND status NOT LIKE 'skipped%'
        GROUP BY status ORDER BY n DESC, status LIMIT 11""", params)
    unknown_statuses = {
        _clean_text(r["status"], 64) or "?": _safe_int(r["n"])
        for r in unknown_rows[:10]}

    attempts_expr = (
        f"SUM(status IN ('failed','rejected_invalid','detect_failed',"
        f"'unknown') "
        f"OR (status='executed' AND action_type IN ({actions_sql})) "
        f"OR (status NOT IN ({known_sql}) "
        f"AND status NOT LIKE 'skipped%') "
        f"OR (status='executed' "
        f"AND action_type NOT IN ({actions_sql})))")
    per_rule_sql = f"""
        SELECT d.rule_id AS rule_id, {{name_expr}} AS name,
          SUM(d.status='executed'
              AND d.action_type IN ({actions_sql})) AS executed,
          SUM(d.status='failed') AS failed,
          SUM(d.status='rejected_invalid') AS rejected_invalid,
          SUM(d.status='detect_failed') AS detect_failed,
          SUM(d.status='pending') AS pending,
          SUM(d.status='pending_approval') AS pending_approval,
          SUM(d.status='unknown') AS unknown_outcome,
          SUM(d.status='executed'
              AND d.action_type NOT IN ({actions_sql}))
            AS executed_invalid_action,
          SUM(d.status NOT IN ({known_sql})
              AND d.status NOT LIKE 'skipped%') AS unknown_status,
          SUM(d.status LIKE 'skipped%') AS skipped,
          {attempts_expr.replace('status', 'd.status')
                        .replace('action_type', 'd.action_type')}
            AS attempts
        FROM {base} d {{join}}
        GROUP BY d.rule_id
        ORDER BY attempts DESC, executed DESC, d.rule_id
        LIMIT {MAX_PER_RULE_ROWS}"""
    per_rule_rows = None
    if "automation_rules" in present:
        try:
            per_rule_rows = _rows(db, per_rule_sql.format(
                name_expr="MIN(substr(r.name,1,121))",
                join="LEFT JOIN (SELECT rule_id, name "
                     "FROM automation_rules GROUP BY rule_id) r "
                     "ON r.rule_id = d.rule_id"), params)
        except sqlite3.Error:
            warnings.append(
                "automation_rules 名称 JOIN 失败，per_rule "
                "降级为无名称查询（执行统计不丢弃）")
    if per_rule_rows is None:
        per_rule_rows = _rows(db, per_rule_sql.format(
            name_expr="NULL", join=""), params)
    per_rule = []
    for row in per_rule_rows:
        attempts = _safe_int(row.get("attempts"))
        executed = _safe_int(row.get("executed"))
        rule_id = _clean_text(row.get("rule_id")) or "?"
        per_rule.append({
            "rule_id": rule_id,
            "name": _clean_text(row.get("name")) or rule_id,
            "executed": executed,
            "failed": _safe_int(row.get("failed")),
            "rejected_invalid": _safe_int(row.get("rejected_invalid")),
            "detect_failed": _safe_int(row.get("detect_failed")),
            "pending": _safe_int(row.get("pending")),
            "pending_approval": _safe_int(
                row.get("pending_approval")),
            "unknown_outcome": _safe_int(row.get("unknown_outcome")),
            "unknown_status": _safe_int(row.get("unknown_status")),
            "executed_invalid_action": _safe_int(
                row.get("executed_invalid_action")),
            "skipped": _safe_int(row.get("skipped")),
            "triggers": attempts,
            "attempts": attempts,
            "success_rate": _rate(executed, attempts),
        })
    per_rule.sort(key=lambda b: (-b["attempts"], b["name"]))

    action_rows = _rows(db, f"""
        SELECT action_type,
          SUM(status='executed') AS executed_raw,
          SUM(status='failed') AS failed,
          SUM(status IN ('rejected_invalid','detect_failed'))
            AS rejected_or_detect
        FROM {base} GROUP BY action_type
        ORDER BY executed_raw DESC, action_type LIMIT 51""", params)
    per_action_map: dict[str, dict] = {}
    for row in action_rows:
        action = _clean_text(row.get("action_type"), 64)
        valid = action in ACTION_TYPES
        key = action if valid else "__invalid__"
        bucket = per_action_map.setdefault(key, {
            "action_type": key, "executed": 0, "failed": 0,
            "rejected_or_detect": 0, "invalid_action": not valid})
        if valid:
            bucket["executed"] += _safe_int(row.get("executed_raw"))
        bucket["failed"] += _safe_int(row.get("failed"))
        bucket["rejected_or_detect"] += _safe_int(
            row.get("rejected_or_detect"))
    per_action = []
    for bucket in per_action_map.values():
        total = bucket["executed"] + bucket["failed"] \
            + bucket["rejected_or_detect"]
        bucket["triggers"] = total
        bucket["attempts"] = total
        bucket["success_rate"] = _rate(bucket["executed"], total) \
            if not bucket["invalid_action"] else None
        per_action.append(bucket)
    per_action.sort(key=lambda b: (-b["attempts"], b["action_type"]))

    day_rows = _rows(db, f"""
        SELECT date(julianday(at), ?) AS day,
          SUM(status='executed'
              AND action_type IN ({actions_sql})) AS executed,
          SUM(status='failed') AS failed,
          SUM(status='rejected_invalid') AS rejected_invalid,
          SUM(status='detect_failed') AS detect_failed,
          SUM(status='pending') AS pending,
          SUM(status='pending_approval') AS pending_approval,
          SUM(status='unknown') AS unknown_outcome,
          SUM(status LIKE 'skipped%') AS skipped,
          {attempts_expr} AS attempts
        FROM {base} GROUP BY day ORDER BY day LIMIT 400""",
        (day_modifier,) + params)
    executions_by_day = {}
    for row in day_rows:
        day = _clean_text(row.get("day"), 10)
        if not day:
            continue
        executions_by_day[day] = {
            "executed": _safe_int(row.get("executed")),
            "failed": _safe_int(row.get("failed")),
            "rejected_invalid": _safe_int(row.get("rejected_invalid")),
            "detect_failed": _safe_int(row.get("detect_failed")),
            "pending": _safe_int(row.get("pending")),
            "pending_approval": _safe_int(
                row.get("pending_approval")),
            "unknown_outcome": _safe_int(row.get("unknown_outcome")),
            "skipped": _safe_int(row.get("skipped")),
            "attempts": _safe_int(row.get("attempts")),
        }
    return (agg, per_rule, _safe_int(agg.get("distinct_rules")),
            per_action, executions_by_day, skipped_breakdown,
            unknown_statuses, duplicate_executions,
            invalid_timestamps)


def _effectiveness_jobs(db: sqlite3.Connection, since_iso: str,
                        until_iso: str, moment: datetime) -> dict:
    cols = _columns(db, "scheduled_runs")
    if not {"started_at", "status"} <= cols:
        raise sqlite3.OperationalError("scheduled_runs 缺列")
    stale_before = (moment - timedelta(
        seconds=RUNNING_STALE_SECONDS)).isoformat()
    row = _rows(db, """
        SELECT
          SUM(in_window) AS runs,
          SUM(in_window AND status='completed') AS completed,
          SUM(in_window AND status='failed') AS failed,
          SUM(in_window AND status='blocked') AS blocked,
          SUM(in_window AND status='error') AS error,
          SUM(in_window AND status='running') AS running_in_window,
          SUM(in_window AND status NOT IN
              ('completed','failed','blocked','error','running'))
            AS other_terminal,
          SUM(status='running' AND started_jd<=julianday(?))
            AS running,
          SUM(status='running' AND started_jd<julianday(?))
            AS running_stale,
          MIN(CASE WHEN status='running' THEN started_at END)
            AS oldest_running
        FROM (SELECT substr(status,1,64) AS status,
                     substr(started_at,1,64) AS started_at,
                     julianday(started_at) AS started_jd,
                     CASE WHEN typeof(started_at)='text'
                          AND length(started_at)<=64
                          AND julianday(started_at)
                              BETWEEN julianday(?) AND julianday(?)
                          THEN 1 ELSE 0 END AS in_window
              FROM scheduled_runs)""",
        (until_iso, stale_before, since_iso, until_iso))[0]
    return row


def format_effectiveness(data: dict) -> str:
    rules = data.get("rules") or {}
    jobs = data.get("scheduled_jobs") or {}
    saved = data.get("time_saved_estimate") or {}
    chains = data.get("chains") or {}
    rate = rules.get("success_rate")
    job_rate = jobs.get("success_rate")
    skipped = rules.get("skipped") or {}
    skipped_text = "、".join(
        f"{_clean_text(k, 64)} {_safe_int(v)}"
        for k, v in list(skipped.items())[:10]) or "无"
    lines = [
        f"自动化效果评估（近 {_safe_int(data.get('window_days'))} 天，"
        f"{_clean_text(data.get('status'), 32)}）：",
        f"- 规则尝试 {_safe_int(rules.get('attempts'))} 次，成功 "
        f"{_safe_int(rules.get('executed'))}，失败 "
        f"{_safe_int(rules.get('failed'))}，拒绝无效 "
        f"{_safe_int(rules.get('rejected_invalid'))}，检测失败 "
        f"{_safe_int(rules.get('detect_failed'))}"
        + (f"，未知状态 {_safe_int(rules.get('unknown_status'))}"
           if rules.get("unknown_status") else "")
        + (f"，结果未知 {_safe_int(rules.get('unknown_outcome'))}"
           if rules.get("unknown_outcome") else "")
        + (f"，pending {_safe_int(rules.get('pending'))}"
           + (f"（疑似遗留 {_safe_int(rules.get('pending_stale'))}）"
              if rules.get("pending_stale") else "")
           if rules.get("pending") else "")
        + (f"，待审批 {_safe_int(rules.get('pending_approval'))}"
           if rules.get("pending_approval") else "")
        + (f"，非法动作成功 "
           f"{_safe_int(rules.get('executed_invalid_action'))}"
           if rules.get("executed_invalid_action") else "")
        + "，成功率 "
        + (f"{rate:.1%}" if isinstance(rate, (int, float))
           else "无数据/降级")
        + f"（分母含拒绝/检测失败），跳过 "
          f"{_safe_int(rules.get('skipped_total'))}（{skipped_text}）",
        f"- 规则链 {_safe_int(chains.get('chains'))} 条，链式执行 "
        f"{_safe_int(chains.get('chained_executions'))} 次，最深 "
        f"{_safe_int(chains.get('max_depth'))}，防环跳过 "
        f"{_safe_int(chains.get('skipped_chain_cycle'))}，深度跳过 "
        f"{_safe_int(chains.get('skipped_chain_depth'))}",
        f"- 定时任务运行 {_safe_int(jobs.get('runs'))} 次，完成 "
        f"{_safe_int(jobs.get('completed'))}，失败 "
        f"{_safe_int(jobs.get('failed'))}，blocked "
        f"{_safe_int(jobs.get('blocked'))}，error "
        f"{_safe_int(jobs.get('error'))}，其他终态 "
        f"{_safe_int(jobs.get('other_terminal'))}，running "
        f"{_safe_int(jobs.get('running'))}"
        + (f"（疑似卡死 {_safe_int(jobs.get('running_stale'))}）"
           if jobs.get("running_stale") else "")
        + "，成功率 "
        + (f"{job_rate:.1%}" if isinstance(job_rate, (int, float))
           else "无数据/降级")
        + "（非 completed 终态均算失败）",
        f"- 节省时间估算：约 {saved.get('net_minutes')} 分钟"
        f"（{saved.get('net_hours')} 小时，毛 "
        f"{saved.get('gross_minutes')} - 失败处理 "
        f"{saved.get('failure_handling_minutes')}；假设估算非实测）",
    ]
    for bucket in (rules.get("per_rule") or [])[:10]:
        if not isinstance(bucket, dict):
            continue
        brate = bucket.get("success_rate")
        extra = ""
        if bucket.get("rejected_invalid") or bucket.get("detect_failed"):
            extra = (f"，拒绝 {_safe_int(bucket.get('rejected_invalid'))}"
                     f"，检测失败 "
                     f"{_safe_int(bucket.get('detect_failed'))}")
        lines.append(
            f"  · {_clean_text(bucket.get('name'))}：尝试 "
            f"{_safe_int(bucket.get('attempts'))}，成功 "
            f"{_safe_int(bucket.get('executed'))}，失败 "
            f"{_safe_int(bucket.get('failed'))}{extra}"
            + (f"，成功率 {brate:.1%}"
               if isinstance(brate, (int, float)) else ""))
    if rules.get("per_rule_truncated"):
        lines.append(
            f"  …per_rule 明细已截断（共 "
            f"{_safe_int(rules.get('per_rule_total'))} 条规则）")
    for warning in (data.get("warnings") or [])[:20]:
        lines.append(f"⚠ {_clean_text(warning, 300)}")
    return "\n".join(lines)[:12000]
