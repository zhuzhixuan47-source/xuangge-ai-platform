"""事件驱动自动化规则（IFTTT 式：当 <事件> 则 <动作>）。

规则持久化到 data/agent_state.sqlite3（automation_rules /
rule_executions）。默认无规则、零自动执行；只有 Cameron 显式
添加并启用的规则才会在 tick 时评估。tick 单步、不常驻、不联网、
不启动 Listener/SCM，可挂 Windows 计划任务/cron 周期调用
（py tools\\rules.py tick），或经对话 /rules tick、调度 tick_all。

事件源（白名单）：
- alert_raised   告警中心出现未确认告警（可按 severity/source/
                 category 过滤；source=rules 的自产告警不触发，
                 防自动化自循环）
- task_failed    队列/对话任务失败（规则自己入队的任务失败
                 不触发，防循环放大）
- health_below   健康分低于阈值（threshold 默认 90）
- schedule       定时（interval_seconds 间隔或 daily_at 每日时刻）
- queue_idle     任务队列空闲（无 queued/running）
- scheduler_stale 调度器长时间未 tick（stale_after_seconds
                 默认 1800；从未 tick 不触发，未挂载不算故障）

动作（白名单，只读/受控，绝不绕安全门）：
- enqueue_task   入队一个任务（执行仍走对话路由/写意图拦截/
                 ticket/审计，规则不构成授权；入队文本另筛
                 写/交易/命令意图）
- generate_report 生成平台报告（落盘走写审批门，范围外 pending
                 等人工批准，路径限 data/reports/*.md）
- create_backup  一键备份（密钥硬排除、轮转，口径同 tools/backup.py）
- notify_alert   向告警中心发通知（severity 限 info/warning，
                 不伪造 critical）

其余动作（shell/写文件/交易/恢复/批准审批等）一律拒绝：添加时
校验，tick 执行前对库中规则再校验（防篡改后越权）。防风暴：
每规则冷却（cooldown_seconds，默认 3600、下限 60）+ 每日触发
上限（daily_limit，默认 10、上限 100）+ 单次 tick 全局执行上限；
同事件键不重复触发（水位 last_event_key）。执行/失败/限流跳过
均落 rule_executions 可审计。
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]

EVENT_TYPES = ("alert_raised", "task_failed", "health_below",
               "schedule", "queue_idle", "scheduler_stale")
ACTION_TYPES = ("enqueue_task", "generate_report", "create_backup",
                "notify_alert")
MAX_RULES = 100
MAX_TICK_EXECUTIONS = 20
COOLDOWN_MIN, COOLDOWN_MAX = 60, 7 * 24 * 3600
DAILY_LIMIT_MIN, DAILY_LIMIT_MAX = 1, 100
_SEVERITIES = ("info", "warning", "critical")
# 一律 fullmatch：$ 锚点会放行尾随换行（如 "03:00\n"）。
_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9_:\-]{0,63}")
_DAILY_RE = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_REPORT_PATH_RE = re.compile(
    r"data/reports/[A-Za-z0-9][A-Za-z0-9_\-]{0,63}\.md")
# 入队文本意图筛查（纵深防御；队列执行层写意图拦截仍是主门）。
# 除写/交易/命令外，报告生成/代码运行/网页抓取在对话路由里是
# 特殊执行面（写审批/沙箱/联网 transport），规则入队一律拒绝
# 路由到它们——那些动作只能走规则白名单动作或人工显式指令。
_BLOCKED_PAYLOAD_WORDS = (
    "删除文件", "修改文件", "写文件", "写入文件", "覆盖文件",
    "新建文件", "创建文件", "编辑文件", "下单", "做多", "做空",
    "转账", "提现", "批准审批", "恢复备份", "执行命令",
    "shell", "rm -rf", "format c:", "powershell", "cmd /c",
    "生成报告", "出报告", "写报告", "汇总报告", "报告生成",
    "platform report",
    "运行代码", "执行代码", "跑代码", "run code",
    "跑测试", "运行测试", "run test",
    "抓取", "抓一下", "获取网页", "打开网页", "网页抓取", "fetch",
)


class RuleError(ValueError):
    """规则定义/操作被拒绝（越权动作、参数非法等）。"""


def _aware(now: datetime | None) -> datetime:
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        raise RuleError("timestamp must be timezone-aware")
    return moment


def _parse_stamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def _check_int(value: Any, name: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise RuleError(f"{name} 须为 {low}..{high} 的整数")
    return value


def _check_keys(mapping: dict, allowed: set[str], label: str) -> None:
    unknown = set(mapping) - allowed
    if unknown:
        raise RuleError(f"{label} 含未知字段 {sorted(unknown)}"
                        f"（允许 {sorted(allowed)}）")


def validate_condition(event_type: str, condition: Any) -> dict:
    if event_type not in EVENT_TYPES:
        raise RuleError(f"事件须为 {EVENT_TYPES} 之一，"
                        f"收到 {event_type!r}")
    if condition is None:
        condition = {}
    if not isinstance(condition, dict):
        raise RuleError("condition 须为对象")
    condition = dict(condition)
    if event_type == "alert_raised":
        _check_keys(condition, {"severity", "source", "category"},
                    "alert_raised 条件")
        if "severity" in condition \
                and condition["severity"] not in _SEVERITIES:
            raise RuleError(f"severity 须为 {_SEVERITIES} 之一")
        for key in ("source", "category"):
            if key in condition and not (
                    isinstance(condition[key], str)
                    and _SLUG_RE.fullmatch(condition[key])):
                raise RuleError(f"{key} 须为小写 slug")
    elif event_type == "task_failed":
        _check_keys(condition, {"source"}, "task_failed 条件")
        if condition.get("source") not in (None, "queue", "chat"):
            raise RuleError("task_failed source 须为 queue/chat")
    elif event_type == "health_below":
        _check_keys(condition, {"threshold"}, "health_below 条件")
        condition["threshold"] = _check_int(
            condition.get("threshold", 90), "threshold", 0, 100)
    elif event_type == "schedule":
        _check_keys(condition, {"interval_seconds", "daily_at"},
                    "schedule 条件")
        has_interval = "interval_seconds" in condition
        has_daily = "daily_at" in condition
        if has_interval == has_daily:
            raise RuleError("schedule 条件须恰含 interval_seconds "
                            "或 daily_at 之一")
        if has_interval:
            condition["interval_seconds"] = _check_int(
                condition["interval_seconds"],
                "interval_seconds", 300, 7 * 24 * 3600)
        elif not (isinstance(condition["daily_at"], str)
                  and _DAILY_RE.fullmatch(condition["daily_at"])):
            raise RuleError("daily_at 须为 HH:MM（24 小时）")
    elif event_type == "queue_idle":
        _check_keys(condition, set(), "queue_idle 条件")
    elif event_type == "scheduler_stale":
        _check_keys(condition, {"stale_after_seconds"},
                    "scheduler_stale 条件")
        condition["stale_after_seconds"] = _check_int(
            condition.get("stale_after_seconds", 1800),
            "stale_after_seconds", 300, 7 * 24 * 3600)
    return condition


def validate_action(action_type: str, params: Any) -> dict:
    if action_type not in ACTION_TYPES:
        raise RuleError(
            f"动作 {action_type!r} 不在白名单 {ACTION_TYPES}；"
            "规则不能执行 shell/写文件/交易/恢复/批准等越权动作")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise RuleError("params 须为对象")
    params = dict(params)
    if action_type == "enqueue_task":
        _check_keys(params, {"payload", "title", "priority"},
                    "enqueue_task 参数")
        payload = params.get("payload")
        if not isinstance(payload, str) or not payload.strip():
            raise RuleError("enqueue_task 需要非空 payload")
        payload = payload.strip()
        if len(payload) > 4000:
            raise RuleError("payload 上限 4000 字符")
        lowered = payload.casefold()
        for word in _BLOCKED_PAYLOAD_WORDS:
            if word in lowered:
                raise RuleError(
                    f"payload 含受限意图「{word}」，规则入队拒绝"
                    "（写/交易/命令类任务不走自动化）")
        params["payload"] = payload
        if "title" in params:
            if not (isinstance(params["title"], str)
                    and 1 <= len(params["title"].strip()) <= 120):
                raise RuleError("title 须为 1..120 字符")
            params["title"] = params["title"].strip()
        if "priority" in params:
            params["priority"] = _check_int(
                params["priority"], "priority", -100, 100)
    elif action_type == "generate_report":
        _check_keys(params, {"output_path", "title"},
                    "generate_report 参数")
        output = params.get(
            "output_path", "data/reports/platform_report.md")
        if not isinstance(output, str) \
                or not _REPORT_PATH_RE.fullmatch(output):
            raise RuleError("output_path 限 data/reports/<名称>.md")
        params["output_path"] = output
        if "title" in params:
            if not (isinstance(params["title"], str)
                    and 1 <= len(params["title"].strip()) <= 120):
                raise RuleError("title 须为 1..120 字符")
            params["title"] = params["title"].strip()
    elif action_type == "create_backup":
        _check_keys(params, {"keep"}, "create_backup 参数")
        params["keep"] = _check_int(params.get("keep", 7), "keep",
                                    1, 30)
    elif action_type == "notify_alert":
        _check_keys(params, {"message", "severity"},
                    "notify_alert 参数")
        message = params.get("message")
        if not isinstance(message, str) or not message.strip():
            raise RuleError("notify_alert 需要非空 message")
        if len(message) > 500:
            raise RuleError("message 上限 500 字符")
        params["message"] = message.strip()
        severity = params.get("severity", "info")
        if severity not in ("info", "warning"):
            raise RuleError("notify_alert severity 限 info/warning"
                            "（规则不伪造 critical）")
        params["severity"] = severity
    return params


@dataclass(frozen=True)
class AutomationRule:
    rule_id: str
    name: str
    event_type: str
    condition: dict
    action_type: str
    params: dict
    enabled: bool
    cooldown_seconds: int
    daily_limit: int
    created_at: str
    updated_at: str
    last_triggered_at: str | None
    last_event_key: str | None
    trigger_count: int

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id, "name": self.name,
            "event_type": self.event_type,
            "condition": self.condition,
            "action_type": self.action_type, "params": self.params,
            "enabled": self.enabled,
            "cooldown_seconds": self.cooldown_seconds,
            "daily_limit": self.daily_limit,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_triggered_at": self.last_triggered_at,
            "last_event_key": self.last_event_key,
            "trigger_count": self.trigger_count}


class RuleEngine:
    """规则存储 + tick 评估。action_runner 可注入（测试/扩展），
    注入时仍先过白名单校验，runner 只收到已校验的规则与事件。"""

    def __init__(self, db_path: str | Path, *,
                 root: str | Path | None = None,
                 data_dir: str | Path | None = None,
                 action_runner: Callable | None = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.root = Path(root) if root else ROOT
        self.data_dir = Path(data_dir) if data_dir \
            else self.db_path.parent
        self._action_runner = action_runner
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS automation_rules (
                    rule_id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    condition_json TEXT NOT NULL DEFAULT '{}',
                    action_type TEXT NOT NULL,
                    params_json TEXT NOT NULL DEFAULT '{}',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    cooldown_seconds INTEGER NOT NULL DEFAULT 3600,
                    daily_limit INTEGER NOT NULL DEFAULT 10,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    last_triggered_at TEXT, last_event_key TEXT,
                    trigger_count INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS rule_executions (
                    execution_id TEXT PRIMARY KEY, rule_id TEXT NOT NULL,
                    at TEXT NOT NULL, event_type TEXT NOT NULL,
                    event_key TEXT NOT NULL, action_type TEXT NOT NULL,
                    status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '')""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_rule_executions_rule "
                "ON rule_executions(rule_id, at DESC)")
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=30,
                             isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    # ---------------------------------------------------------- 规则 CRUD
    def add_rule(self, name: str, event_type: str, action_type: str,
                 *, condition: dict | None = None,
                 params: dict | None = None,
                 cooldown_seconds: int = 3600, daily_limit: int = 10,
                 enabled: bool = True,
                 now: datetime | None = None) -> AutomationRule:
        moment = _aware(now)
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
            raise RuleError("规则名须为 1..80 字符")
        condition = validate_condition(event_type, condition)
        params = validate_action(action_type, params)
        _check_int(cooldown_seconds, "cooldown_seconds",
                   COOLDOWN_MIN, COOLDOWN_MAX)
        _check_int(daily_limit, "daily_limit",
                   DAILY_LIMIT_MIN, DAILY_LIMIT_MAX)
        rule_id = f"rule-{uuid.uuid4().hex[:12]}"
        stamp = moment.isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute(
                "SELECT COUNT(*) FROM automation_rules").fetchone()[0]
            if count >= MAX_RULES:
                db.rollback()
                raise RuleError(f"规则数上限 {MAX_RULES}")
            try:
                db.execute(
                    "INSERT INTO automation_rules VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?,0)",
                    (rule_id, name.strip(), event_type,
                     json.dumps(condition, ensure_ascii=False),
                     action_type,
                     json.dumps(params, ensure_ascii=False),
                     1 if enabled else 0, cooldown_seconds,
                     daily_limit, stamp, stamp, None, None))
            except sqlite3.IntegrityError:
                db.rollback()
                raise RuleError(f"规则名已存在：{name.strip()}")
            db.commit()
        rule = self.get_rule(rule_id)
        assert rule is not None
        return rule

    @staticmethod
    def _rule(row: sqlite3.Row) -> AutomationRule:
        def load(raw):
            try:
                value = json.loads(raw or "{}")
                return value if isinstance(value, dict) else {}
            except (TypeError, ValueError, RecursionError):
                return {"__corrupt__": True}
        return AutomationRule(
            rule_id=row["rule_id"], name=row["name"],
            event_type=row["event_type"],
            condition=load(row["condition_json"]),
            action_type=row["action_type"],
            params=load(row["params_json"]),
            enabled=bool(row["enabled"]),
            cooldown_seconds=row["cooldown_seconds"],
            daily_limit=row["daily_limit"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_triggered_at=row["last_triggered_at"],
            last_event_key=row["last_event_key"],
            trigger_count=row["trigger_count"])

    def list_rules(self, *, enabled_only: bool = False
                   ) -> list[AutomationRule]:
        query = "SELECT * FROM automation_rules"
        if enabled_only:
            query += " WHERE enabled=1"
        query += " ORDER BY created_at, rule_id"
        with closing(self._connect()) as db:
            return [self._rule(r) for r in db.execute(query)]

    def get_rule(self, rule_id_or_name: str) -> AutomationRule | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM automation_rules "
                "WHERE rule_id=? OR name=?",
                (rule_id_or_name, rule_id_or_name)).fetchone()
        return self._rule(row) if row else None

    def set_enabled(self, rule_id_or_name: str, enabled: bool,
                    now: datetime | None = None) -> AutomationRule:
        rule = self.get_rule(rule_id_or_name)
        if rule is None:
            raise RuleError(f"未知规则：{rule_id_or_name}")
        with closing(self._connect()) as db:
            db.execute(
                "UPDATE automation_rules SET enabled=?, updated_at=? "
                "WHERE rule_id=?",
                (1 if enabled else 0, _aware(now).isoformat(),
                 rule.rule_id))
            db.commit()
        updated = self.get_rule(rule.rule_id)
        assert updated is not None
        return updated

    def remove_rule(self, rule_id_or_name: str) -> AutomationRule:
        rule = self.get_rule(rule_id_or_name)
        if rule is None:
            raise RuleError(f"未知规则：{rule_id_or_name}")
        with closing(self._connect()) as db:
            db.execute("DELETE FROM automation_rules WHERE rule_id=?",
                       (rule.rule_id,))
            db.commit()
        return rule

    def executions(self, limit: int = 20) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise RuleError("limit 须为 1..200 的整数")
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM rule_executions ORDER BY at DESC, "
                "execution_id DESC LIMIT ?", (limit,))]

    # ---------------------------------------------------------- 事件检测
    def _ro_query(self, query: str, params: tuple = ()) -> list[dict]:
        """只读查同库表；表不存在/损坏降级为空（不建表）。"""
        try:
            with closing(sqlite3.connect(
                    f"file:{self.db_path}?mode=ro", uri=True)) as db:
                db.row_factory = sqlite3.Row
                return [dict(r) for r in db.execute(query, params)]
        except sqlite3.Error:
            return []

    def _detect(self, rule: AutomationRule,
                now: datetime) -> tuple[str, str] | None:
        """返回 (event_key, detail) 或 None（未触发/同事件已处理）。"""
        cond = rule.condition
        if rule.event_type == "alert_raised":
            rows = self._ro_query(
                "SELECT * FROM platform_alerts WHERE acknowledged=0 "
                "AND source != 'rules' ORDER BY last_at DESC LIMIT 50")
            for row in rows:
                if cond.get("severity") \
                        and row["severity"] != cond["severity"]:
                    continue
                if cond.get("source") \
                        and row["source"] != cond["source"]:
                    continue
                if cond.get("category") \
                        and row["category"] != cond["category"]:
                    continue
                key = f"alert:{row['alert_id']}:{row['occurrences']}"
                if key == rule.last_event_key:
                    return None
                return key, (f"告警 [{row['severity']}] "
                             f"{row['source']}/{row['category']}："
                             f"{str(row['message'])[:200]}")
            return None
        if rule.event_type == "task_failed":
            candidates: list[tuple[str, str, str]] = []
            if cond.get("source") in (None, "queue"):
                for row in self._ro_query(
                        "SELECT queue_id, title, source, finished_at "
                        "FROM task_queue WHERE status='failed' "
                        "ORDER BY finished_at DESC LIMIT 20"):
                    if str(row["source"]).startswith("rule:") \
                            or str(row["source"]) == "rules":
                        continue  # 规则自产任务失败不触发，防循环
                    candidates.append((
                        str(row["finished_at"] or ""),
                        f"queue:{row['queue_id']}",
                        f"队列任务失败 {row['queue_id']}"
                        f"「{row['title']}」"))
            if cond.get("source") in (None, "chat"):
                # 只认真实对话失败：队列执行落 agent_tasks 时
                # source='queue'（含规则自产 rule:* 入队），调度
                # source='schedule:*'、目标 source='goal:*' 均不
                # 算 chat 失败，防规则自产任务失败自循环、也防
                # 同一队列失败被 queue/chat 两键重复触发。
                for row in self._ro_query(
                        "SELECT task_id, goal, created_at "
                        "FROM agent_tasks WHERE status='failed' "
                        "AND source='chat' "
                        "ORDER BY created_at DESC LIMIT 20"):
                    candidates.append((
                        str(row["created_at"] or ""),
                        f"chat:{row['task_id']}",
                        f"对话任务失败 {row['task_id']}："
                        f"{str(row['goal'])[:120]}"))
            if not candidates:
                return None
            candidates.sort(reverse=True)
            _stamp, key, detail = candidates[0]
            if key == rule.last_event_key:
                return None
            return key, detail
        if rule.event_type == "health_below":
            from .observability import collect_health
            health = collect_health(self.root, self.data_dir)
            threshold = cond.get("threshold", 90)
            if health["score"] >= threshold:
                return None
            key = f"health:{health['score']}:{now.date().isoformat()}"
            if key == rule.last_event_key:
                return None
            issues = "；".join(
                f"{i['name']}：{i['detail']}"
                for i in health["issues"][:3])
            return key, (f"健康分 {health['score']}/100 "
                         f"低于阈值 {threshold}"
                         + (f"（{issues}）" if issues else ""))
        if rule.event_type == "schedule":
            if "daily_at" in cond:
                hour, minute = (int(p) for p in
                                cond["daily_at"].split(":"))
                due_at = datetime.combine(
                    now.date(), time(hour, minute), tzinfo=now.tzinfo)
                if now < due_at:
                    return None
                key = f"daily:{now.date().isoformat()}"
                if key == rule.last_event_key:
                    return None
                return key, f"每日 {cond['daily_at']} 定时到达"
            interval = cond["interval_seconds"]
            base = _parse_stamp(rule.last_triggered_at) \
                or _parse_stamp(rule.created_at) or now
            if (now - base).total_seconds() < interval:
                return None
            key = f"interval:{int(now.timestamp()) // interval}"
            if key == rule.last_event_key:
                return None
            return key, f"间隔 {interval} 秒定时到达"
        if rule.event_type == "queue_idle":
            rows = self._ro_query(
                "SELECT status, COUNT(*) AS n, MAX(updated_at) AS last "
                "FROM task_queue GROUP BY status")
            active = sum(r["n"] for r in rows
                         if r["status"] in ("queued", "running"))
            if active:
                return None
            last = max((str(r["last"] or "") for r in rows),
                       default="empty")
            key = f"idle:{last}:{now.date().isoformat()}"
            if key == rule.last_event_key:
                return None
            return key, "任务队列空闲（无 queued/running）"
        if rule.event_type == "scheduler_stale":
            from .scheduler_setup import collect_scheduler_health
            threshold = cond.get("stale_after_seconds", 1800)
            health = collect_scheduler_health(
                self.data_dir, now=now,
                stale_after_seconds=threshold)
            if not health["stale"]:
                return None
            key = (f"scheduler_stale:{health['last_tick_at']}:"
                   f"{now.date().isoformat()}")
            if key == rule.last_event_key:
                return None
            age_minutes = (health["age_seconds"] or 0) // 60
            return key, (f"调度器已 {age_minutes} 分钟未 tick"
                         f"（上次 {str(health['last_tick_at'])[:19]}，"
                         f"阈值 {threshold // 60} 分钟）")
        return None

    # ---------------------------------------------------------- 动作执行
    def _execute_action(self, rule: AutomationRule, event_key: str,
                        detail: str, now: datetime) -> str:
        if self._action_runner is not None:
            result = self._action_runner(rule, event_key, detail)
            return str(result)[:500]
        params = rule.params
        if rule.action_type == "enqueue_task":
            from .task_queue import TaskQueue
            task = TaskQueue(self.db_path).submit(
                params["payload"],
                title=params.get("title")
                or f"规则「{rule.name}」触发任务",
                priority=params.get("priority", 0),
                source=f"rule:{rule.rule_id}"[:64],
                idempotency_key=f"rule:{rule.rule_id}:{event_key}",
                now=now)
            return f"已入队 {task.queue_id}（{task.status}）"
        if rule.action_type == "generate_report":
            from .document_tools import submit_report
            result = submit_report(
                root=self.root, data_dir=self.data_dir,
                output_path=params["output_path"],
                title=params.get("title",
                                 "轩哥AI智能体平台运行报告"))
            return (f"报告 {result['path']} 状态 {result['status']}"
                    f"（审批门 decided_by={result.get('decided_by')}）")
        if rule.action_type == "create_backup":
            from .data_backup import create_backup
            result = create_backup(self.root, keep=params["keep"],
                                   now=now)
            return f"备份完成 {result['name']}"
        if rule.action_type == "notify_alert":
            from .observability import AlertStore
            alert = AlertStore(self.db_path).raise_alert(
                source="rules", category="automation",
                severity=params["severity"],
                message=f"规则「{rule.name}」：{params['message']}"
                        f"（触发：{detail[:160]}）",
                dedupe_key=f"rule:{rule.rule_id}:{event_key}",
                now=now)
            return f"已通知告警中心 {alert['alert_id']}"
        raise RuleError(f"动作 {rule.action_type!r} 不在白名单")

    # ---------------------------------------------------------- tick
    def _record(self, rule: AutomationRule, now: datetime,
                event_key: str, status: str, detail: str) -> None:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if status.startswith("skipped") or status in (
                    "rejected_invalid", "detect_failed"):
                # 同事件同跳过/拒绝/检测失败原因只记一次，防刷屏。
                exists = db.execute(
                    "SELECT 1 FROM rule_executions WHERE rule_id=? "
                    "AND event_key=? AND status=? LIMIT 1",
                    (rule.rule_id, event_key, status)).fetchone()
                if exists:
                    db.commit()
                    return
            db.execute(
                "INSERT INTO rule_executions VALUES (?,?,?,?,?,?,?,?)",
                (f"exec-{uuid.uuid4().hex[:12]}", rule.rule_id,
                 now.isoformat(), rule.event_type, event_key,
                 rule.action_type, status, detail[:1000]))
            db.commit()

    def _today_count(self, rule_id: str, now: datetime) -> int:
        rows = self._ro_query(
            "SELECT at FROM rule_executions WHERE rule_id=? "
            "AND status IN ('executed','failed')", (rule_id,))
        count = 0
        for row in rows:
            stamp = _parse_stamp(row["at"])
            if stamp and stamp.astimezone(now.tzinfo).date() \
                    == now.date():
                count += 1
        return count

    def tick(self, now: datetime | None = None) -> list[dict]:
        """单步评估全部启用规则；返回本轮逐规则结果。

        无规则/无触发返回 []。限流跳过不更新水位，冷却/次日后
        同事件仍可触发；执行成功/失败更新水位与冷却起算点。
        """
        moment = _aware(now)
        results: list[dict] = []
        executed = 0
        for rule in self.list_rules(enabled_only=True):
            base = {"rule_id": rule.rule_id, "name": rule.name,
                    "event_type": rule.event_type,
                    "action_type": rule.action_type}
            # 执行前再校验：库中规则被篡改成越权动作也拒绝。
            # 必须用校验的规范化返回值执行（默认值填充、payload/
            # message/title strip 等），不能校验完又用库中原值。
            try:
                condition = validate_condition(
                    rule.event_type, rule.condition)
                params = validate_action(rule.action_type, rule.params)
                _check_int(rule.cooldown_seconds, "cooldown_seconds",
                           COOLDOWN_MIN, COOLDOWN_MAX)
                _check_int(rule.daily_limit, "daily_limit",
                           DAILY_LIMIT_MIN, DAILY_LIMIT_MAX)
            except (RuleError, TypeError, ValueError) as exc:
                key = f"invalid:{moment.date().isoformat()}"
                self._record(rule, moment, key, "rejected_invalid",
                             str(exc))
                results.append(base | {
                    "status": "rejected_invalid",
                    "event_key": key, "detail": str(exc)})
                continue
            rule = replace(rule, condition=condition, params=params)
            try:
                detected = self._detect(rule, moment)
            except Exception as exc:
                # 单规则检测异常（如事件表结构损坏、健康收集
                # 失败）只记该规则 detect_failed，不拖垮整个
                # tick 其余规则；不更新水位，下格可重试。
                key = f"detect_error:{moment.date().isoformat()}"
                detail = f"{type(exc).__name__}: {exc}"[:500]
                self._record(rule, moment, key, "detect_failed",
                             detail)
                results.append(base | {
                    "status": "detect_failed",
                    "event_key": key, "detail": detail})
                continue
            if detected is None:
                continue
            event_key, detail = detected
            last = _parse_stamp(rule.last_triggered_at)
            if last and (moment - last).total_seconds() \
                    < rule.cooldown_seconds:
                self._record(rule, moment, event_key,
                             "skipped_cooldown", detail)
                results.append(base | {
                    "status": "skipped_cooldown",
                    "event_key": event_key, "detail": detail})
                continue
            if self._today_count(rule.rule_id, moment) \
                    >= rule.daily_limit:
                self._record(rule, moment, event_key,
                             "skipped_daily_limit", detail)
                results.append(base | {
                    "status": "skipped_daily_limit",
                    "event_key": event_key, "detail": detail})
                continue
            if executed >= MAX_TICK_EXECUTIONS:
                results.append(base | {
                    "status": "skipped_tick_cap",
                    "event_key": event_key, "detail": detail})
                continue
            executed += 1
            try:
                outcome = self._execute_action(
                    rule, event_key, detail, moment)
                status = "executed"
            except Exception as exc:  # 动作失败不拖垮其余规则
                outcome = f"{type(exc).__name__}: {exc}"[:500]
                status = "failed"
            with closing(self._connect()) as db:
                db.execute(
                    "UPDATE automation_rules SET "
                    "last_triggered_at=?, last_event_key=?, "
                    "trigger_count=trigger_count+1, updated_at=? "
                    "WHERE rule_id=?",
                    (moment.isoformat(), event_key,
                     moment.isoformat(), rule.rule_id))
                db.commit()
            self._record(rule, moment, event_key, status,
                         f"{detail} → {outcome}")
            results.append(base | {
                "status": status, "event_key": event_key,
                "detail": detail, "outcome": outcome})
        return results


def collect_rules(data_dir: str | Path) -> dict:
    """仪表盘/状态聚合：只读查询，缺失/损坏降级，不崩溃不建表。"""
    empty = {"available": False, "rules": [], "enabled_count": 0,
             "total": 0, "executions": []}
    db_path = Path(data_dir) / "agent_state.sqlite3"
    if not db_path.exists():
        return empty
    try:
        with closing(sqlite3.connect(
                f"file:{db_path}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            tables = {r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if "automation_rules" not in tables:
                return empty
            rules = [RuleEngine._rule(r).to_dict() for r in db.execute(
                "SELECT * FROM automation_rules "
                "ORDER BY created_at, rule_id")]
            executions = []
            if "rule_executions" in tables:
                executions = [dict(r) for r in db.execute(
                    "SELECT * FROM rule_executions ORDER BY at DESC, "
                    "execution_id DESC LIMIT 10")]
        return {"available": True, "rules": rules,
                "enabled_count": sum(1 for r in rules if r["enabled"]),
                "total": len(rules), "executions": executions}
    except Exception as exc:
        return empty | {"error": type(exc).__name__}


def format_rules(data: dict) -> str:
    rules = data.get("rules") or []
    if not rules:
        return ("尚无自动化规则（默认不自动执行）。"
                "添加：py tools\\rules.py add --name 每日备份 "
                "--event schedule --daily-at 03:00 "
                "--action create_backup")
    lines = [f"自动化规则 {data.get('total', len(rules))} 条"
             f"（启用 {data.get('enabled_count', 0)}，"
             "管理用 tools/rules.py，评估用 /rules tick）："]
    for rule in rules:
        state = "已启用" if rule.get("enabled") else "已禁用"
        lines.append(
            f"- {rule.get('name')}({rule.get('rule_id')}) [{state}] "
            f"当 {rule.get('event_type')} "
            f"{json.dumps(rule.get('condition') or {}, ensure_ascii=False)} "
            f"则 {rule.get('action_type')} "
            f"{json.dumps(rule.get('params') or {}, ensure_ascii=False)}"
            f" · 冷却 {rule.get('cooldown_seconds')}s"
            f" · 每日上限 {rule.get('daily_limit')}"
            f" · 已触发 {rule.get('trigger_count', 0)} 次")
    executions = data.get("executions") or []
    if executions:
        lines.append("最近执行：")
        for item in executions[:5]:
            lines.append(
                f"- {str(item.get('at') or '')[:19]} "
                f"[{item.get('status')}] "
                f"{str(item.get('detail') or '')[:160]}")
    return "\n".join(lines)
