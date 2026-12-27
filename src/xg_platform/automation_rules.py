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
- rule_executed  另一条规则执行完成/失败（规则链：condition
                 source_rule 指定上游规则名/id，省略为任意其他
                 规则；status 默认 executed，可选 failed）。
                 自身执行永不触发自己；链以 chain_id 传播，
                 同链同一规则只执行一次（防环），链深上限
                 MAX_CHAIN_DEPTH，超限/成环跳过并留痕。链中
                 每条规则仍过全部校验/冷却/每日上限，链不
                 构成授权、不放大动作白名单。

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
校验，tick 执行前对库中规则再校验（防篡改后越权）。enqueue_task
另经 NLU 归一 + route_task 按 tool_id 白名单放行（只读 project/
doc/data 工具），报告/网页/代码/测试/插件/技能等特殊执行面一律
拒绝，黑名单只作纵深。防风暴：每规则冷却（cooldown_seconds，
默认 3600、下限 60）+ 每日触发上限（daily_limit，默认 10、上限
100）+ 单次 tick 全局执行上限；同事件键不重复触发（水位
last_event_key + 执行账本按序消费）。执行前在 BEGIN IMMEDIATE
事务内原子认领（pending 记录 + 水位/冷却/日计数复检同事务落盘，
再释放锁执行动作、最后 finalize），并发 tick 同规则只跑一次，
崩溃窗口不重放（pending 超时转 unknown，结果未知不自动重跑）。
事件只认规则创建/最近启用之后的新鲜事件，陈旧事件不重放；状态
损坏一律 fail-closed 拒绝并告警。执行/失败/限流跳过均落
rule_executions 可审计，规则增删启停落 rule_audit。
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
               "schedule", "queue_idle", "scheduler_stale",
               "rule_executed")
MAX_CHAIN_DEPTH = 5
ACTION_TYPES = ("enqueue_task", "generate_report", "create_backup",
                "notify_alert")
MAX_RULES = 100
MAX_TICK_EXECUTIONS = 20
# 链事件新鲜度窗口：上游执行超过该年龄不再传播（防停机多日后
# 陈旧事件重放）；另须不早于下游创建/最近启用时刻。
CHAIN_EVENT_MAX_AGE_SECONDS = 7 * 24 * 3600
# pending 认领超时：动作进程崩溃遗留的认领转 unknown，不重放。
PENDING_CLAIM_STALE_SECONDS = 6 * 3600
# 跳过/拒绝类执行记录保留期（executed/failed/pending_approval
# 等终局账本长期保留，供事件消费去重与审计）。
SKIPPED_RETENTION_DAYS = 180
# 已消费事件账本状态：命中即不再重复消费同一事件键。
# skipped_cooldown/daily_limit/tick_cap 不在内（限流后可重试）。
_CONSUMED_STATUSES = ("executed", "failed", "pending",
                      "pending_approval", "unknown",
                      "skipped_chain_depth", "skipped_chain_cycle",
                      "rejected_invalid")
# enqueue_task 放行的只读工具（与 readonly_agent_loop 的
# READONLY_TOOL_IDS 同口径；其余 tool_id 一律拒绝）。
_ENQUEUE_ALLOWED_TOOLS = frozenset({
    "project.list_directory", "project.read_text",
    "project.read_test_result", "project.search_files",
    "project.grep_files", "project.git_status",
    "project.system_info", "doc.parse", "data.analyze"})
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07"
                      r"|\x1b[@-Z\\-_]")
_RULE_ID_NAME_RE = re.compile(r"rule-[0-9a-f]{8,}", re.I)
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
    "platform report", "做报告", "搞报告", "弄报告", "写份报告",
    "出份报告", "来份报告", "报告汇总", "生成周报",
    "运行代码", "执行代码", "跑代码", "run code", "执行一下代码",
    "跑测试", "运行测试", "run test",
    "抓取", "抓一下", "获取网页", "打开网页", "网页抓取", "fetch",
    "浏览网页", "访问网页", "上网查", "网上查",
    # 插件工具动词（route_task 插件面，纵深拦截）。
    "字数统计", "统计字数", "提取关键词", "关键词提取",
    "情感分析", "文本摘要", "数值统计", "数学计算", "格式转换",
    "转换格式",
)


class RuleError(ValueError):
    """规则定义/操作被拒绝（越权动作、参数非法等）。"""


class _CorruptState(RuleError):
    """库中规则状态损坏（fail-closed 拒绝，不降级通配/无冷却）。"""


class _CorruptEvent(RuleError):
    """单条事件记录损坏：终局拒绝该事件并推进水位，不 wedge。"""

    def __init__(self, event_key: str, detail: str):
        super().__init__(detail)
        self.event_key = event_key
        self.detail = detail


class _DetectQueryError(RuntimeError):
    """事件表查询失败（区别于表不存在的合法空结果）。"""


def _has_control(text: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def _check_no_control(value: str, label: str) -> str:
    if _has_control(value):
        raise RuleError(f"{label} 不得含控制字符（终端注入防护）")
    return value


def _clean_terminal(value: Any) -> str:
    """format/落库前剥离 ANSI 转义与 C0/DEL 控制字符。"""
    text = _ANSI_RE.sub("", str(value if value is not None else ""))
    return "".join(c if ord(c) >= 32 and ord(c) != 127 else " "
                   for c in text)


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
    if condition.get("__corrupt__"):
        raise _CorruptState(
            "condition_json 损坏（非对象/不可解析），拒绝评估")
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
    elif event_type == "rule_executed":
        _check_keys(condition, {"source_rule", "status"},
                    "rule_executed 条件")
        if "source_rule" in condition:
            source = condition["source_rule"]
            if not isinstance(source, str) \
                    or not 1 <= len(source.strip()) <= 80 \
                    or _has_control(source):
                raise RuleError(
                    "source_rule 须为 1..80 字符的上游规则名/id")
            condition["source_rule"] = source.strip()
        status = condition.get("status", "executed")
        if status not in ("executed", "failed"):
            raise RuleError(
                "rule_executed status 须为 executed/failed")
        condition["status"] = status
    return condition


_SKILL_CACHE: dict = {}


def _load_skills_cached(skills_dir: Path | None) -> dict:
    """技能表缓存（按目录文件签名失效），供入队技能面拦截。"""
    from .skills import DEFAULT_SKILLS_DIR, load_skills
    directory = Path(skills_dir) if skills_dir else DEFAULT_SKILLS_DIR
    try:
        signature = tuple(sorted(
            (p.name, p.stat().st_mtime_ns, p.stat().st_size)
            for p in directory.glob("*.json"))) \
            if directory.is_dir() else ()
    except OSError:
        signature = None
    cached = _SKILL_CACHE.get(str(directory))
    if cached is not None and signature is not None \
            and cached[0] == signature:
        return cached[1]
    skills = load_skills(directory)
    if signature is not None:
        _SKILL_CACHE[str(directory)] = (signature, skills)
    return skills


def _check_skill_surface(texts: list[str],
                         skills_dir: Path | None) -> None:
    """payload 命中任一技能触发词即拒绝（技能是特殊执行面，
    规则入队不走技能；启用与否都拒，防启用后被旧规则借道）。"""
    try:
        skills = _load_skills_cached(skills_dir)
    except Exception as exc:
        raise RuleError(
            f"技能表不可读，入队 fail-closed 拒绝："
            f"{type(exc).__name__}") from exc
    if not skills:
        return
    from .skills import match_skill_with_hits
    for text in texts:
        matched = match_skill_with_hits(text, skills)
        if matched is not None:
            raise RuleError(
                f"payload 命中技能「{matched[0].name}」触发词，"
                "规则入队拒绝技能执行面")


def _validate_enqueue_payload(payload: str,
                              skills_dir: Path | None = None) -> None:
    """入队文本校验：NLU 归一后黑名单纵深 + route_task 按
    tool_id 白名单放行（整句与复合子指令逐段校验），拒绝
    report/web/code/test/plugin/skill 等特殊执行面与写/交易/
    未启用领域意图。同义词（搞个报告/上网查）先归一再筛，
    黑名单不再被口语绕过。"""
    from .nlu import normalize_text
    try:
        normalized, _notes = normalize_text(payload)
    except ValueError as exc:
        raise RuleError(f"payload 归一失败：{exc}") from exc
    for text in (payload, normalized):
        lowered = text.casefold()
        for word in _BLOCKED_PAYLOAD_WORDS:
            if word in lowered:
                raise RuleError(
                    f"payload 含受限意图「{word}」，规则入队拒绝"
                    "（写/交易/命令/特殊执行面不走自动化）")
    from .agent_chat import route_task
    from .conversation import split_compound_detailed
    segments = [s.text for s in split_compound_detailed(payload)
                if s.text.strip()] or [payload]
    texts = [payload, normalized]
    for segment in segments:
        try:
            seg_normalized, _ = normalize_text(segment)
        except ValueError:
            seg_normalized = segment
        texts.append(seg_normalized)
        for candidate in {segment, seg_normalized}:
            try:
                routed = route_task(candidate)
            except ValueError as exc:
                raise RuleError(
                    f"payload 路由校验失败：{exc}") from exc
            if routed.action != "execute" \
                    or routed.tool_id not in _ENQUEUE_ALLOWED_TOOLS:
                raise RuleError(
                    "payload 路由到非白名单执行面"
                    f"（action={routed.action}，"
                    f"tool={routed.tool_id}），规则入队拒绝"
                    "（仅放行只读 project/doc/data 工具）")
            routed_normalized = routed.normalized_goal or ""
            texts.append(routed_normalized)
            lowered = routed_normalized.casefold()
            for word in _BLOCKED_PAYLOAD_WORDS:
                if word in lowered:
                    raise RuleError(
                        f"payload 归一后含受限意图「{word}」，"
                        "规则入队拒绝")
    _check_skill_surface(texts, skills_dir)


def validate_action(action_type: str, params: Any) -> dict:
    if action_type not in ACTION_TYPES:
        raise RuleError(
            f"动作 {action_type!r} 不在白名单 {ACTION_TYPES}；"
            "规则不能执行 shell/写文件/交易/恢复/批准等越权动作")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise RuleError("params 须为对象")
    if params.get("__corrupt__"):
        raise _CorruptState(
            "params_json 损坏（非对象/不可解析），拒绝评估")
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
        _check_no_control(payload, "payload")
        _validate_enqueue_payload(payload)
        params["payload"] = payload
        if "title" in params:
            if not (isinstance(params["title"], str)
                    and 1 <= len(params["title"].strip()) <= 120):
                raise RuleError("title 须为 1..120 字符")
            params["title"] = _check_no_control(
                params["title"].strip(), "title")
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
            params["title"] = _check_no_control(
                params["title"].strip(), "title")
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
        params["message"] = _check_no_control(
            message.strip(), "message")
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
    enabled_since: str | None = None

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
            "trigger_count": self.trigger_count,
            "enabled_since": self.enabled_since}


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
                    trigger_count INTEGER NOT NULL DEFAULT 0,
                    enabled_since TEXT)""")
            db.execute("""
                CREATE TABLE IF NOT EXISTS rule_executions (
                    execution_id TEXT PRIMARY KEY, rule_id TEXT NOT NULL,
                    at TEXT NOT NULL, event_type TEXT NOT NULL,
                    event_key TEXT NOT NULL, action_type TEXT NOT NULL,
                    status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '')""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_rule_executions_rule "
                "ON rule_executions(rule_id, at DESC)")
            # 规则链列迁移（旧库加列；历史行 chain_id 为 NULL，
            # 按链根口径处理，不回填伪造链关系）。
            cols = {r[1] for r in db.execute(
                "PRAGMA table_info(rule_executions)")}
            for col, ddl in (
                    ("chain_id", "ALTER TABLE rule_executions "
                                 "ADD COLUMN chain_id TEXT"),
                    ("chain_depth", "ALTER TABLE rule_executions "
                                    "ADD COLUMN chain_depth "
                                    "INTEGER NOT NULL DEFAULT 0"),
                    ("parent_execution_id",
                     "ALTER TABLE rule_executions ADD COLUMN "
                     "parent_execution_id TEXT")):
                if col not in cols:
                    db.execute(ddl)
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_rule_executions_chain "
                "ON rule_executions(chain_id, rule_id)")
            # enabled_since 迁移：事件新鲜度基线（创建/最近启用
            # 时刻）；旧库启用中规则以 created_at 回填，不伪造。
            rule_cols = {r[1] for r in db.execute(
                "PRAGMA table_info(automation_rules)")}
            if "enabled_since" not in rule_cols:
                db.execute(
                    "ALTER TABLE automation_rules "
                    "ADD COLUMN enabled_since TEXT")
            db.execute(
                "UPDATE automation_rules SET enabled_since=created_at "
                "WHERE enabled=1 AND enabled_since IS NULL")
            # CRUD 审计表（同库，随整库备份；observability 只读
            # 聚合不依赖它，旧库恢复后由本迁移补建）。
            db.execute("""
                CREATE TABLE IF NOT EXISTS rule_audit (
                    audit_id TEXT PRIMARY KEY, rule_id TEXT NOT NULL,
                    at TEXT NOT NULL, action TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '')""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_rule_executions_event "
                "ON rule_executions(rule_id, event_key, status)")
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_rule_executions_status "
                "ON rule_executions(status, at)")
            # 原子认领纵深：同一 (rule,event) / (chain,rule) 至多
            # 一条 pending。存量已有重复 pending 时跳过建索引，
            # BEGIN IMMEDIATE 认领事务内的复检仍保证原子性。
            for index_name, columns, where in (
                    ("idx_rule_exec_pending_event",
                     "rule_id, event_key", "status='pending'"),
                    ("idx_rule_exec_pending_chain",
                     "chain_id, rule_id",
                     "status='pending' AND chain_id IS NOT NULL")):
                exists = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' "
                    "AND name=?", (index_name,)).fetchone()
                if exists:
                    continue
                dup = db.execute(
                    f"SELECT 1 FROM rule_executions WHERE {where} "
                    f"GROUP BY {columns} HAVING COUNT(*)>1 "
                    "LIMIT 1").fetchone()
                if dup:
                    continue
                db.execute(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} "
                    f"ON rule_executions({columns}) WHERE {where}")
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
        name = _check_no_control(name.strip(), "规则名")
        # 规则名不得冒充 rule_id 形态，避免与他人 rule_id 碰撞
        # 造成 get_rule/source_rule 解析歧义。
        if name.casefold().startswith("rule-") \
                or _RULE_ID_NAME_RE.fullmatch(name):
            raise RuleError(
                "规则名不得为 rule- 前缀/rule_id 形态（防碰撞）")
        condition = validate_condition(event_type, condition)
        params = validate_action(action_type, params)
        if action_type == "enqueue_task":
            # 本引擎 root 下的技能表同样拦截（validate_action
            # 已查默认技能表；自定义 root 技能在此补查）。
            _validate_enqueue_payload(
                params["payload"], skills_dir=self.root / "skills")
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
            if db.execute(
                    "SELECT 1 FROM automation_rules WHERE rule_id=?",
                    (name,)).fetchone():
                db.rollback()
                raise RuleError(
                    f"规则名与现存 rule_id 碰撞：{name}")
            # source_rule 添加时解析固化为上游 rule_id（id 优先、
            # 其次名）；上游尚不存在时保留原值，运行时按名解析。
            if event_type == "rule_executed" \
                    and condition.get("source_rule"):
                source = condition["source_rule"]
                upstream = db.execute(
                    "SELECT rule_id FROM automation_rules "
                    "WHERE rule_id=?", (source,)).fetchone() \
                    or db.execute(
                        "SELECT rule_id FROM automation_rules "
                        "WHERE name=?", (source,)).fetchone()
                if upstream:
                    condition = dict(
                        condition, source_rule=upstream[0])
            try:
                db.execute(
                    "INSERT INTO automation_rules (rule_id, name, "
                    "event_type, condition_json, action_type, "
                    "params_json, enabled, cooldown_seconds, "
                    "daily_limit, created_at, updated_at, "
                    "last_triggered_at, last_event_key, "
                    "trigger_count, enabled_since) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)",
                    (rule_id, name, event_type,
                     json.dumps(condition, ensure_ascii=False),
                     action_type,
                     json.dumps(params, ensure_ascii=False),
                     1 if enabled else 0, cooldown_seconds,
                     daily_limit, stamp, stamp, None, None,
                     stamp if enabled else None))
            except sqlite3.IntegrityError:
                db.rollback()
                raise RuleError(f"规则名已存在：{name}")
            self._audit(db, rule_id, stamp, "rule_added",
                        f"添加规则「{name}」{event_type}→{action_type}"
                        f" enabled={bool(enabled)}")
            db.commit()
        rule = self.get_rule(rule_id)
        assert rule is not None
        return rule

    @staticmethod
    def _audit(db: sqlite3.Connection, rule_id: str, stamp: str,
               action: str, detail: str) -> None:
        db.execute(
            "INSERT INTO rule_audit VALUES (?,?,?,?,?)",
            (f"audit-{uuid.uuid4().hex[:12]}", rule_id, stamp,
             action, _clean_terminal(detail)[:1000]))

    @staticmethod
    def _rule(row: sqlite3.Row) -> AutomationRule:
        def load(raw):
            # 非 dict JSON 一律 corrupt 标记，绝不降级为 {} 通配/
            # 默认参数执行（fail-closed，tick 校验时拒绝）。
            try:
                value = json.loads(raw) if isinstance(raw, str) \
                    else None
            except (TypeError, ValueError, RecursionError):
                return {"__corrupt__": True}
            return value if isinstance(value, dict) \
                else {"__corrupt__": True}
        keys = row.keys()
        return AutomationRule(
            rule_id=row["rule_id"], name=row["name"],
            event_type=row["event_type"],
            condition=load(row["condition_json"]),
            action_type=row["action_type"],
            params=load(row["params_json"]),
            enabled=row["enabled"] == 1,
            cooldown_seconds=row["cooldown_seconds"],
            daily_limit=row["daily_limit"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            last_triggered_at=row["last_triggered_at"],
            last_event_key=row["last_event_key"],
            trigger_count=row["trigger_count"],
            enabled_since=(row["enabled_since"]
                           if "enabled_since" in keys else None))

    def list_rules(self, *, enabled_only: bool = False
                   ) -> list[AutomationRule]:
        query = "SELECT * FROM automation_rules"
        if enabled_only:
            query += " WHERE enabled=1"
        query += " ORDER BY created_at, rule_id"
        with closing(self._connect()) as db:
            return [self._rule(r) for r in db.execute(query)]

    def get_rule(self, rule_id_or_name: str) -> AutomationRule | None:
        # id 优先：存量规则名与他人 rule_id 碰撞时不串规则。
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM automation_rules WHERE rule_id=?",
                (rule_id_or_name,)).fetchone() or db.execute(
                    "SELECT * FROM automation_rules WHERE name=?",
                    (rule_id_or_name,)).fetchone()
        return self._rule(row) if row else None

    def set_enabled(self, rule_id_or_name: str, enabled: bool,
                    now: datetime | None = None) -> AutomationRule:
        rule = self.get_rule(rule_id_or_name)
        if rule is None:
            raise RuleError(f"未知规则：{rule_id_or_name}")
        stamp = _aware(now).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if enabled:
                # 重启用重置新鲜度基线：禁用期间/启用前的陈旧
                # 事件不重放。
                db.execute(
                    "UPDATE automation_rules SET enabled=1, "
                    "enabled_since=?, updated_at=? WHERE rule_id=?",
                    (stamp, stamp, rule.rule_id))
            else:
                db.execute(
                    "UPDATE automation_rules SET enabled=0, "
                    "updated_at=? WHERE rule_id=?",
                    (stamp, rule.rule_id))
            self._audit(
                db, rule.rule_id, stamp,
                "rule_enabled" if enabled else "rule_disabled",
                f"{'启用' if enabled else '禁用'}规则"
                f"「{_clean_terminal(rule.name)}」")
            db.commit()
        updated = self.get_rule(rule.rule_id)
        assert updated is not None
        return updated

    def remove_rule(self, rule_id_or_name: str,
                    now: datetime | None = None) -> AutomationRule:
        rule = self.get_rule(rule_id_or_name)
        if rule is None:
            raise RuleError(f"未知规则：{rule_id_or_name}")
        stamp = _aware(now).isoformat()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM automation_rules WHERE rule_id=?",
                       (rule.rule_id,))
            self._audit(db, rule.rule_id, stamp, "rule_removed",
                        f"删除规则「{_clean_terminal(rule.name)}」"
                        f"{rule.event_type}→{rule.action_type}")
            db.commit()
        return rule

    def audit_log(self, limit: int = 20) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise RuleError("limit 须为 1..200 的整数")
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM rule_audit ORDER BY at DESC, "
                "rowid DESC LIMIT ?", (limit,))]

    def executions(self, limit: int = 20) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise RuleError("limit 须为 1..200 的整数")
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM rule_executions ORDER BY at DESC, "
                "rowid DESC LIMIT ?", (limit,))]

    # ---------------------------------------------------------- 事件检测
    def _ro_query(self, query: str, params: tuple = ()) -> list[dict]:
        """只读查同库表。表不存在是合法空结果（事件源未建表）；
        其余查询失败（列缺失/库损坏/锁）抛 _DetectQueryError，
        调用方 fail-closed，绝不降级为空导致日计数清零/防环失效。
        """
        try:
            with closing(sqlite3.connect(
                    Path(self.db_path).expanduser().resolve()
                        .as_uri() + "?mode=ro", uri=True,
                    timeout=30)) as db:
                db.row_factory = sqlite3.Row
                return [dict(r) for r in db.execute(query, params)]
        except sqlite3.Error as exc:
            if "no such table" in str(exc):
                return []
            raise _DetectQueryError(
                f"{type(exc).__name__}: {exc}") from exc

    def _table_exists(self, table: str) -> bool:
        rows = self._ro_query(
            "SELECT 1 AS hit FROM sqlite_master WHERE type='table' "
            "AND name=?", (table,))
        return bool(rows)

    @staticmethod
    def _baseline(rule: AutomationRule) -> datetime:
        """事件新鲜度基线：最近启用时刻，旧规则回退创建时间。
        基线时间损坏 fail-closed（不视为无基线放行陈旧事件）。"""
        raw = rule.enabled_since or rule.created_at
        parsed = _parse_stamp(raw if isinstance(raw, str) else None)
        if parsed is None:
            raise _CorruptState(
                f"规则时间基线损坏（enabled_since/created_at="
                f"{raw!r}），拒绝评估")
        return parsed

    @staticmethod
    def _consumed_sql(key_expr: str) -> str:
        statuses = ",".join(f"'{s}'" for s in _CONSUMED_STATUSES)
        return (f"NOT EXISTS (SELECT 1 FROM rule_executions x "
                f"WHERE x.rule_id=? AND x.event_key={key_expr} "
                f"AND x.status IN ({statuses}))")

    def _detect(self, rule: AutomationRule,
                now: datetime) -> tuple | None:
        """返回 (event_key, detail, chain|None) 或 None。

        事件型源（alert/task_failed/rule_executed）按发生序消费
        最早一条未消费事件（执行账本 NOT EXISTS 去重，相当于
        每规则事件游标），不再只看最新一条丢事件；且只认基线
        （创建/最近启用）之后的新鲜事件。终局跳过/拒绝的事件
        落账本后不再重报。
        """
        cond = rule.condition
        baseline = self._baseline(rule).isoformat()
        if rule.event_type == "alert_raised":
            clauses = ["acknowledged=0", "source != 'rules'",
                       "datetime(last_at) >= datetime(?)",
                       self._consumed_sql(
                           "'alert:' || alert_id || ':' "
                           "|| occurrences")]
            params: list = [baseline, rule.rule_id]
            for key in ("severity", "source", "category"):
                if cond.get(key):
                    clauses.append(f"{key}=?")
                    params.append(cond[key])
            # 规则自产任务的队列失败告警（source='queue'、
            # dedupe_key='queue:<queue_id>' 且任务 source 为
            # rule:*）不触发，防 queue_idle+enqueue 失败自循环。
            if self._table_exists("task_queue"):
                clauses.append(
                    "NOT EXISTS (SELECT 1 FROM task_queue q "
                    "WHERE platform_alerts.dedupe_key="
                    "'queue:' || q.queue_id AND (q.source LIKE "
                    "'rule:%' OR q.source='rules'))")
            # 队列执行落 agent_tasks 的失败告警（source='chat'
            # 但任务 source='queue'/'rule:*'）同样排除：真实
            # 对话失败 source='chat' 仍触发，队列失败由上面的
            # queue 告警单键触发，不双触发不自循环。
            if self._table_exists("agent_tasks"):
                clauses.append(
                    "NOT EXISTS (SELECT 1 FROM agent_tasks t "
                    "WHERE platform_alerts.dedupe_key="
                    "'task:' || t.task_id AND (t.source='queue' "
                    "OR t.source LIKE 'rule:%' "
                    "OR t.source='rules'))")
            rows = self._ro_query(
                "SELECT rowid AS _rowid, * FROM platform_alerts "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY datetime(last_at) ASC, rowid ASC LIMIT 50",
                tuple(params))
            for row in rows:
                key = f"alert:{row['alert_id']}:{row['occurrences']}"
                if key == rule.last_event_key:
                    continue
                if not isinstance(row["alert_id"], str) \
                        or type(row["occurrences"]) is not int \
                        or row["occurrences"] < 1 \
                        or not isinstance(row["severity"], str) \
                        or not isinstance(row["source"], str) \
                        or not isinstance(row["category"], str) \
                        or not isinstance(row["message"], str):
                    raise _CorruptEvent(
                        key, f"告警记录字段损坏（{key}），"
                             "终局拒绝该事件")
                return key, _clean_terminal(
                    f"告警 [{row['severity']}] "
                    f"{row['source']}/{row['category']}："
                    f"{row['message'][:200]}"), None
            return None
        if rule.event_type == "task_failed":
            candidates: list[tuple[datetime, str, str]] = []
            if cond.get("source") in (None, "queue"):
                for row in self._ro_query(
                        "SELECT queue_id, title, source, finished_at "
                        "FROM task_queue WHERE status='failed' "
                        "AND source NOT LIKE 'rule:%' "
                        "AND source != 'rules' "
                        "AND datetime(finished_at) >= datetime(?) "
                        f"AND {self._consumed_sql(chr(39)+'queue:'+chr(39)+' || queue_id')} "
                        "ORDER BY datetime(finished_at) ASC, "
                        "seq ASC LIMIT 50",
                        (baseline, rule.rule_id)):
                    key = f"queue:{row['queue_id']}"
                    stamp = _parse_stamp(row["finished_at"])
                    if not isinstance(row["queue_id"], str) \
                            or stamp is None:
                        raise _CorruptEvent(
                            key, f"队列失败记录损坏（{key}），"
                                 "终局拒绝该事件")
                    candidates.append((
                        stamp, key, _clean_terminal(
                            f"队列任务失败 {row['queue_id']}"
                            f"「{row['title']}」")))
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
                        "AND datetime(created_at) >= datetime(?) "
                        f"AND {self._consumed_sql("'chat:' || task_id")} "
                        "ORDER BY datetime(created_at) ASC, "
                        "rowid ASC LIMIT 50",
                        (baseline, rule.rule_id)):
                    key = f"chat:{row['task_id']}"
                    stamp = _parse_stamp(row["created_at"])
                    if not isinstance(row["task_id"], str) \
                            or stamp is None:
                        raise _CorruptEvent(
                            key, f"对话失败记录损坏（{key}），"
                                 "终局拒绝该事件")
                    candidates.append((
                        stamp, key, _clean_terminal(
                            f"对话任务失败 {row['task_id']}："
                            f"{str(row['goal'])[:120]}")))
            candidates = [c for c in candidates
                          if c[1] != rule.last_event_key]
            if not candidates:
                return None
            candidates.sort(key=lambda c: (c[0], c[1]))
            _stamp, key, detail = candidates[0]
            return key, detail, None
        if rule.event_type == "health_below":
            from .observability import collect_health
            health = collect_health(self.root, self.data_dir)
            threshold = cond.get("threshold", 90)
            score = health.get("score")
            if type(score) is not int or not 0 <= score <= 100:
                raise _DetectQueryError(
                    f"健康分损坏：{score!r}，fail-closed 不触发")
            if score >= threshold:
                return None
            key = f"health:{score}:{now.date().isoformat()}"
            if key == rule.last_event_key:
                return None
            issues = "；".join(
                f"{i['name']}：{i['detail']}"
                for i in health.get("issues", [])[:3]
                if isinstance(i, dict))
            return key, _clean_terminal(
                f"健康分 {score}/100 低于阈值 {threshold}"
                + (f"（{issues}）" if issues else "")), None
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
                return key, f"每日 {cond['daily_at']} 定时到达", None
            interval = cond["interval_seconds"]
            base = _parse_stamp(rule.last_triggered_at) \
                or _parse_stamp(rule.created_at)
            if base is None:
                raise _CorruptState(
                    "schedule 基线时间损坏，拒绝评估")
            if (now - base).total_seconds() < interval:
                return None
            key = f"interval:{int(now.timestamp()) // interval}"
            if key == rule.last_event_key:
                return None
            return key, f"间隔 {interval} 秒定时到达", None
        if rule.event_type == "queue_idle":
            rows = self._ro_query(
                "SELECT status, COUNT(*) AS n FROM task_queue "
                "GROUP BY status")
            active = 0
            for row in rows:
                if type(row["n"]) is not int:
                    raise _DetectQueryError(
                        "task_queue 计数损坏，fail-closed 不触发")
                if row["status"] in ("queued", "running"):
                    active += row["n"]
            if active:
                return None
            # 事件键只看非规则任务的更新：规则自己入队/完成的
            # 任务更新不重武装 queue_idle，防自循环。
            last_rows = self._ro_query(
                "SELECT MAX(updated_at) AS last FROM task_queue "
                "WHERE source NOT LIKE 'rule:%' "
                "AND source != 'rules'")
            last = str(last_rows[0]["last"] or "empty") \
                if last_rows else "empty"
            key = f"idle:{last}:{now.date().isoformat()}"
            if key == rule.last_event_key:
                return None
            return key, "任务队列空闲（无 queued/running）", None
        if rule.event_type == "scheduler_stale":
            from .scheduler_setup import collect_scheduler_health
            threshold = cond.get("stale_after_seconds", 1800)
            health = collect_scheduler_health(
                self.data_dir, now=now,
                stale_after_seconds=threshold)
            if not health.get("stale"):
                return None
            key = (f"scheduler_stale:{health.get('last_tick_at')}:"
                   f"{now.date().isoformat()}")
            if key == rule.last_event_key:
                return None
            age = health.get("age_seconds")
            age_minutes = age // 60 if type(age) is int else 0
            return key, _clean_terminal(
                f"调度器已 {age_minutes} 分钟未 tick"
                f"（上次 {str(health.get('last_tick_at'))[:19]}，"
                f"阈值 {threshold // 60} 分钟）"), None
        if rule.event_type == "rule_executed":
            # 规则链：上游执行记录即事件。自身执行永不触发自己；
            # 跳过/pending/拒绝类记录不构成链事件，只有
            # executed/failed 才传播（pending_approval 不传播）。
            status = cond.get("status", "executed")
            source = cond.get("source_rule")
            clauses = ["e.status=?", "e.rule_id != ?",
                       "datetime(e.at) >= datetime(?)",
                       "datetime(e.at) >= datetime(?)",
                       self._consumed_sql(
                           "'rule_exec:' || e.execution_id")]
            fresh_since = (now - timedelta(
                seconds=CHAIN_EVENT_MAX_AGE_SECONDS)).isoformat()
            params = [status, rule.rule_id, baseline, fresh_since,
                      rule.rule_id]
            if source:
                # id 优先：source 命中现存 rule_id 时只按 id 匹配，
                # 不被同名规则串扰；否则按 id/名兼容解析（下游
                # 先于上游添加时 source_rule 保留名）。
                id_hit = self._ro_query(
                    "SELECT 1 AS hit FROM automation_rules "
                    "WHERE rule_id=?", (source,))
                if id_hit:
                    clauses.append("e.rule_id=?")
                    params.append(source)
                else:
                    clauses.append(
                        "(e.rule_id=? OR r.name=?)")
                    params.extend([source, source])
            rows = self._ro_query(
                "SELECT e.execution_id, e.rule_id, e.at, e.status, "
                "e.chain_id, e.chain_depth, r.name AS rule_name "
                "FROM rule_executions e LEFT JOIN automation_rules r "
                "ON r.rule_id = e.rule_id "
                f"WHERE {' AND '.join(clauses)} "
                "ORDER BY e.rowid ASC LIMIT 50",
                tuple(params))
            for row in rows:
                key = f"rule_exec:{row['execution_id']}"
                if key == rule.last_event_key:
                    continue
                stamp = _parse_stamp(row["at"])
                depth = row["chain_depth"]
                if not isinstance(row["execution_id"], str) \
                        or not isinstance(row["rule_id"], str) \
                        or stamp is None \
                        or stamp > now + timedelta(hours=1) \
                        or type(depth) is not int \
                        or not 0 <= depth <= MAX_CHAIN_DEPTH \
                        or (row["chain_id"] is not None
                            and not isinstance(row["chain_id"], str)):
                    # 链深非法/时间损坏/未来事件：终局拒绝，
                    # 绝不重置深度 0 放行。
                    raise _CorruptEvent(
                        key, f"上游执行记录损坏（{key}，"
                             f"chain_depth={depth!r}），"
                             "终局拒绝该链事件")
                chain = {
                    "chain_id": row["chain_id"]
                    or row["execution_id"],
                    "parent_depth": depth,
                    "parent_execution_id": row["execution_id"],
                    "parent_rule_id": row["rule_id"],
                    "parent_rule_name": row["rule_name"]
                    or row["rule_id"],
                }
                return key, _clean_terminal(
                    f"上游规则「{chain['parent_rule_name']}」"
                    f"{status}（链深 {depth}）"), chain
            return None
        return None


    # ---------------------------------------------------------- 动作执行
    def _execute_action(self, rule: AutomationRule, event_key: str,
                        detail: str, now: datetime
                        ) -> tuple[str, str]:
        """返回 (outcome, status)：status 为 executed /
        pending_approval / failed。报告审批 pending 不是
        executed，不计成功、不传播规则链。幂等键：入队
        idempotency_key、通知 dedupe_key 均含 rule+event；
        备份/报告靠原子认领 pending 账本防重放。"""
        if self._action_runner is not None:
            result = self._action_runner(rule, event_key, detail)
            return _clean_terminal(str(result))[:500], "executed"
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
            return (f"已入队 {task.queue_id}（{task.status}）",
                    "executed")
        if rule.action_type == "generate_report":
            from .document_tools import submit_report
            result = submit_report(
                root=self.root, data_dir=self.data_dir,
                output_path=params["output_path"],
                title=params.get("title",
                                 "轩哥AI智能体平台运行报告"))
            outcome = (f"报告 {result['path']} 状态 "
                       f"{result['status']}（审批门 "
                       f"decided_by={result.get('decided_by')}）")
            if result.get("status") == "executed" \
                    or result.get("executed"):
                return outcome, "executed"
            if result.get("status") == "pending":
                return outcome, "pending_approval"
            return outcome, "failed"
        if rule.action_type == "create_backup":
            from .data_backup import create_backup
            result = create_backup(self.root, keep=params["keep"],
                                   now=now)
            return f"备份完成 {result['name']}", "executed"
        if rule.action_type == "notify_alert":
            from .observability import AlertStore
            alert = AlertStore(self.db_path).raise_alert(
                source="rules", category="automation",
                severity=params["severity"],
                message=_clean_terminal(
                    f"规则「{rule.name}」：{params['message']}"
                    f"（触发：{detail[:160]}）"),
                dedupe_key=f"rule:{rule.rule_id}:{event_key}",
                now=now)
            return f"已通知告警中心 {alert['alert_id']}", "executed"
        raise RuleError(f"动作 {rule.action_type!r} 不在白名单")

    # ---------------------------------------------------------- tick
    def _record(self, rule: AutomationRule, now: datetime,
                event_key: str, status: str, detail: str, *,
                execution_id: str | None = None,
                chain_id: str | None = None, chain_depth: int = 0,
                parent_execution_id: str | None = None,
                advance_watermark: bool = False) -> str:
        """落一条执行记录；跳过/拒绝/检测失败同事件同状态去重。
        advance_watermark 用于终局跳过/拒绝：推进水位，该事件
        不再每 tick 重报（账本去重另作纵深）。"""
        detail = _clean_terminal(detail)[:1000]
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if status.startswith("skipped") or status in (
                    "rejected_invalid", "detect_failed"):
                exists = db.execute(
                    "SELECT 1 FROM rule_executions WHERE rule_id=? "
                    "AND event_key=? AND status=? LIMIT 1",
                    (rule.rule_id, event_key, status)).fetchone()
                if exists:
                    if advance_watermark:
                        db.execute(
                            "UPDATE automation_rules SET "
                            "last_event_key=?, updated_at=? "
                            "WHERE rule_id=?",
                            (event_key, now.isoformat(),
                             rule.rule_id))
                    db.commit()
                    return execution_id or ""
            execution_id = execution_id \
                or f"exec-{uuid.uuid4().hex[:12]}"
            db.execute(
                "INSERT INTO rule_executions (execution_id, rule_id, "
                "at, event_type, event_key, action_type, status, "
                "detail, chain_id, chain_depth, "
                "parent_execution_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (execution_id, rule.rule_id,
                 now.isoformat(), rule.event_type, event_key,
                 rule.action_type, status, detail,
                 chain_id, chain_depth, parent_execution_id))
            if advance_watermark:
                db.execute(
                    "UPDATE automation_rules SET last_event_key=?, "
                    "updated_at=? WHERE rule_id=?",
                    (event_key, now.isoformat(), rule.rule_id))
            db.commit()
            return execution_id

    def _today_count(self, rule_id: str, now: datetime,
                     db: sqlite3.Connection | None = None) -> int:
        """今日已认领/执行次数：SQL 按日界聚合，不全历史加载。
        pending/pending_approval/unknown 均占额（认领即计数，
        崩溃不释放额度）；at 损坏的行 fail-closed 计入今日。
        查询失败抛错，调用方拒绝执行，绝不降级为 0。"""
        day_start = datetime.combine(
            now.date(), time.min, tzinfo=now.tzinfo)
        day_end = day_start + timedelta(days=1)
        query = (
            "SELECT COUNT(*) FROM rule_executions WHERE rule_id=? "
            "AND status IN ('executed','failed','pending',"
            "'pending_approval','unknown') "
            "AND (datetime(at) IS NULL "
            "OR (datetime(at) >= datetime(?) "
            "AND datetime(at) < datetime(?)))")
        params = (rule_id, day_start.isoformat(),
                  day_end.isoformat())
        if db is not None:
            return int(db.execute(query, params).fetchone()[0])
        with closing(self._connect()) as own:
            return int(own.execute(query, params).fetchone()[0])

    @staticmethod
    def _chain_order(rules: list[AutomationRule]
                     ) -> list[AutomationRule]:
        """拓扑排序：rule_executed 下游排在上游之后，同 tick 内
        链可逐级传播（与添加顺序无关）。成环部分保持原序，
        由同链防重复/深度上限在运行时有界终止。id 优先于名。"""
        by_key: dict[str, AutomationRule] = {}
        for rule in rules:
            if isinstance(rule.name, str):
                by_key[rule.name] = rule
        for rule in rules:
            by_key[rule.rule_id] = rule
        deps: dict[str, set[str]] = {r.rule_id: set() for r in rules}
        for rule in rules:
            if rule.event_type != "rule_executed":
                continue
            cond = rule.condition if isinstance(
                rule.condition, dict) else {}
            source = cond.get("source_rule")
            if isinstance(source, str) and source in by_key:
                upstream = by_key[source]
                if upstream.rule_id != rule.rule_id:
                    deps[rule.rule_id].add(upstream.rule_id)
            elif source is None:
                # 通配链规则排在全部非链规则之后。
                deps[rule.rule_id].update(
                    r.rule_id for r in rules
                    if r.event_type != "rule_executed"
                    and r.rule_id != rule.rule_id)
        ordered: list[AutomationRule] = []
        placed: set[str] = set()
        remaining = list(rules)
        while remaining:
            ready = [r for r in remaining
                     if deps[r.rule_id] <= placed]
            if not ready:  # 成环：原序收尾，运行时防环
                ordered.extend(remaining)
                break
            for rule in ready:
                ordered.append(rule)
                placed.add(rule.rule_id)
                remaining.remove(rule)
        return ordered

    def _chain_visited(self, chain_id: str, rule_id: str,
                       db: sqlite3.Connection | None = None
                       ) -> bool:
        """该规则是否已在本链认领/执行过。查询失败抛错
        （fail-closed），绝不降级 False 放行成环。"""
        query = (
            "SELECT 1 FROM rule_executions WHERE chain_id=? "
            "AND rule_id=? AND status IN ('executed','failed',"
            "'pending','pending_approval','unknown') LIMIT 1")
        if db is not None:
            return db.execute(
                query, (chain_id, rule_id)).fetchone() is not None
        with closing(self._connect()) as own:
            return own.execute(
                query, (chain_id, rule_id)).fetchone() is not None

    def _validate_rule_state(self, rule: AutomationRule
                             ) -> AutomationRule:
        """tick 前全量再校验（定义+状态），返回规范化规则。
        任一损坏抛 RuleError/_CorruptState，调用方拒绝并告警。"""
        if not isinstance(rule.name, str) \
                or not 1 <= len(rule.name.strip()) <= 80 \
                or _has_control(rule.name):
            raise _CorruptState("规则名损坏/含控制字符，拒绝评估")
        condition = validate_condition(rule.event_type,
                                       rule.condition)
        params = validate_action(rule.action_type, rule.params)
        if rule.action_type == "enqueue_task":
            _validate_enqueue_payload(
                params["payload"], skills_dir=self.root / "skills")
        _check_int(rule.cooldown_seconds, "cooldown_seconds",
                   COOLDOWN_MIN, COOLDOWN_MAX)
        _check_int(rule.daily_limit, "daily_limit",
                   DAILY_LIMIT_MIN, DAILY_LIMIT_MAX)
        if type(rule.trigger_count) is not int \
                or rule.trigger_count < 0:
            raise _CorruptState(
                f"trigger_count 损坏：{rule.trigger_count!r}")
        for label, raw in (
                ("created_at", rule.created_at),
                ("enabled_since", rule.enabled_since),
                ("last_triggered_at", rule.last_triggered_at)):
            if raw is not None and _parse_stamp(
                    raw if isinstance(raw, str) else None) is None:
                raise _CorruptState(
                    f"{label} 时间不可解析：{raw!r}，"
                    "fail-closed 拒绝（不视为无冷却/无基线）")
        if rule.last_event_key is not None and (
                not isinstance(rule.last_event_key, str)
                or _has_control(rule.last_event_key)):
            raise _CorruptState("last_event_key 损坏，拒绝评估")
        self._baseline(rule)
        return replace(rule, condition=condition, params=params)

    def _raise_corrupt_alert(self, rule: AutomationRule,
                             detail: str, now: datetime) -> None:
        """状态损坏告警（source=rules 不触发 alert_raised，
        dedupe 按规则+日合并，不刷屏）。告警失败不拖垮 tick，
        rejected_invalid 账本本身即审计。"""
        try:
            from .observability import AlertStore
            AlertStore(self.db_path).raise_alert(
                source="rules", category="automation_corrupt",
                severity="warning",
                message=_clean_terminal(
                    f"自动化规则「{rule.name}」({rule.rule_id}) "
                    f"状态损坏已拒绝评估：{detail}")[:500],
                dedupe_key=(f"rule-corrupt:{rule.rule_id}:"
                            f"{now.date().isoformat()}"),
                now=now)
        except Exception:
            pass

    def _reap_stale_pending(self, now: datetime) -> None:
        """pending 认领超时转 unknown（结果未知，绝不重放）；
        顺带按保留期清理旧跳过/拒绝记录（有界批量）。"""
        cutoff = (now - timedelta(
            seconds=PENDING_CLAIM_STALE_SECONDS)).isoformat()
        prune_before = (now - timedelta(
            days=SKIPPED_RETENTION_DAYS)).isoformat()
        try:
            with closing(self._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "UPDATE rule_executions SET status='unknown', "
                    "detail=detail || '；认领超时未 finalize，"
                    "结果未知不重放' WHERE status='pending' "
                    "AND datetime(at) < datetime(?)", (cutoff,))
                db.execute(
                    "DELETE FROM rule_executions WHERE rowid IN "
                    "(SELECT rowid FROM rule_executions WHERE "
                    "(status LIKE 'skipped%' OR status IN "
                    "('rejected_invalid','detect_failed')) "
                    "AND datetime(at) < datetime(?) "
                    "ORDER BY at LIMIT 500)", (prune_before,))
                db.commit()
        except sqlite3.Error:
            pass  # 清理失败不阻断 tick；pending 仍占额防重放

    def _claim(self, rule: AutomationRule, event_key: str,
               detail: str, chain: dict | None, now: datetime
               ) -> tuple[str, str, int] | tuple[None, str, int]:
        """原子认领：BEGIN IMMEDIATE 内复检新鲜规则行（启用/
        水位/账本已消费/链防环/冷却/日计数）并同事务插入
        pending 记录 + 推进水位/冷却起算/trigger_count，提交
        后才执行动作。并发 tick 只有一个认领成功；崩溃在动作
        前后均不重放（pending 账本 + 水位已落盘）。
        返回 (execution_id, chain_id, chain_depth) 或
        (None, 跳过状态, chain_depth)。"""
        execution_id = f"exec-{uuid.uuid4().hex[:12]}"
        chain_id = chain["chain_id"] if chain else execution_id
        chain_depth = chain["parent_depth"] + 1 if chain else 0
        parent_id = chain["parent_execution_id"] if chain else None
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM automation_rules WHERE rule_id=?",
                (rule.rule_id,)).fetchone()
            if row is None or row["enabled"] != 1:
                db.rollback()
                return None, "skipped_disabled", chain_depth
            fresh = self._rule(row)
            try:
                fresh = self._validate_rule_state(fresh)
            except RuleError:
                db.rollback()
                raise
            if fresh.last_event_key == event_key:
                db.rollback()
                return None, "skipped_concurrent", chain_depth
            consumed = db.execute(
                "SELECT 1 FROM rule_executions WHERE rule_id=? "
                "AND event_key=? AND status IN ("
                + ",".join(f"'{s}'" for s in _CONSUMED_STATUSES)
                + ") LIMIT 1",
                (rule.rule_id, event_key)).fetchone()
            if consumed:
                db.rollback()
                return None, "skipped_concurrent", chain_depth
            if chain is not None and self._chain_visited(
                    chain_id, rule.rule_id, db=db):
                db.rollback()
                return None, "skipped_chain_cycle", chain_depth
            last = _parse_stamp(fresh.last_triggered_at)
            if last and (now - last).total_seconds() \
                    < fresh.cooldown_seconds:
                db.rollback()
                return None, "skipped_cooldown", chain_depth
            if self._today_count(rule.rule_id, now, db=db) \
                    >= fresh.daily_limit:
                db.rollback()
                return None, "skipped_daily_limit", chain_depth
            try:
                db.execute(
                    "INSERT INTO rule_executions (execution_id, "
                    "rule_id, at, event_type, event_key, "
                    "action_type, status, detail, chain_id, "
                    "chain_depth, parent_execution_id) "
                    "VALUES (?,?,?,?,?,?, 'pending',?,?,?,?)",
                    (execution_id, rule.rule_id, now.isoformat(),
                     fresh.event_type, event_key, fresh.action_type,
                     _clean_terminal(
                         f"{detail} → 已原子认领，执行中")[:1000],
                     chain_id, chain_depth, parent_id))
            except sqlite3.IntegrityError:
                db.rollback()
                return None, "skipped_concurrent", chain_depth
            updated = db.execute(
                "UPDATE automation_rules SET last_triggered_at=?, "
                "last_event_key=?, trigger_count=trigger_count+1, "
                "updated_at=? WHERE rule_id=? AND enabled=1 "
                "AND (last_event_key IS NULL "
                "OR last_event_key != ?)",
                (now.isoformat(), event_key, now.isoformat(),
                 rule.rule_id, event_key)).rowcount
            if updated != 1:
                db.rollback()
                return None, "skipped_concurrent", chain_depth
            db.commit()
        return execution_id, chain_id, chain_depth

    def _finalize(self, rule: AutomationRule, execution_id: str,
                  event_key: str, status: str, detail: str,
                  chain_id: str, chain_depth: int,
                  parent_execution_id: str | None,
                  now: datetime) -> bool:
        """pending → 终局状态。finalize 失败返回 False：
        pending 账本与水位已在认领时落盘，事件不重放，
        pending 超时转 unknown 保留审计。"""
        try:
            with closing(self._connect()) as db:
                db.execute("BEGIN IMMEDIATE")
                changed = db.execute(
                    "UPDATE rule_executions SET status=?, detail=? "
                    "WHERE execution_id=? AND status IN "
                    "('pending','unknown')",
                    (status, _clean_terminal(detail)[:1000],
                     execution_id)).rowcount
                if changed != 1:
                    # 认领行被外部删除：补插终局记录留审计。
                    db.execute(
                        "INSERT OR IGNORE INTO rule_executions "
                        "(execution_id, rule_id, at, event_type, "
                        "event_key, action_type, status, detail, "
                        "chain_id, chain_depth, "
                        "parent_execution_id) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (execution_id, rule.rule_id,
                         now.isoformat(), rule.event_type, event_key,
                         rule.action_type, status,
                         _clean_terminal(detail)[:1000], chain_id,
                         chain_depth, parent_execution_id))
                db.commit()
            return True
        except sqlite3.Error:
            return False

    def tick(self, now: datetime | None = None) -> list[dict]:
        """单步评估全部启用规则；返回本轮逐规则结果。

        无规则/无触发返回 []。限流跳过（冷却/日上限/tick 上限）
        不更新水位，冷却/次日后同事件仍可触发；终局跳过
        （链深/成环/事件损坏）推进水位不重报；执行经原子认领，
        并发 tick 同规则同事件只跑一次。
        """
        moment = _aware(now)
        self._reap_stale_pending(moment)
        results: list[dict] = []
        executed = 0
        for rule in self._chain_order(
                self.list_rules(enabled_only=True)):
            base = {"rule_id": rule.rule_id,
                    "name": _clean_terminal(rule.name),
                    "event_type": rule.event_type,
                    "action_type": rule.action_type}
            # 执行前再校验：库中规则被篡改成越权动作/状态损坏
            # 也拒绝。用规范化返回值执行，不用库中原值。
            try:
                rule = self._validate_rule_state(rule)
            except (RuleError, TypeError, ValueError) as exc:
                key = f"invalid:{moment.date().isoformat()}"
                detail = _clean_terminal(str(exc))[:500]
                self._record(rule, moment, key, "rejected_invalid",
                             detail)
                if isinstance(exc, _CorruptState):
                    self._raise_corrupt_alert(rule, detail, moment)
                results.append(base | {
                    "status": "rejected_invalid",
                    "event_key": key, "detail": detail})
                continue
            try:
                detected = self._detect(rule, moment)
            except _CorruptEvent as exc:
                # 单条事件损坏：终局拒绝并推进水位，后续事件
                # 下一 tick 继续消费，不 wedge 不重报。
                self._record(rule, moment, exc.event_key,
                             "rejected_invalid", exc.detail,
                             advance_watermark=True)
                self._raise_corrupt_alert(rule, exc.detail, moment)
                results.append(base | {
                    "status": "rejected_invalid",
                    "event_key": exc.event_key,
                    "detail": exc.detail})
                continue
            except Exception as exc:
                # 单规则检测异常只记 detect_failed，不拖垮其余
                # 规则；不更新水位，下格可重试。
                key = f"detect_error:{moment.date().isoformat()}"
                detail = _clean_terminal(
                    f"{type(exc).__name__}: {exc}")[:500]
                self._record(rule, moment, key, "detect_failed",
                             detail)
                results.append(base | {
                    "status": "detect_failed",
                    "event_key": key, "detail": detail})
                continue
            if detected is None:
                continue
            event_key, detail = detected[0], detected[1]
            chain = detected[2] if len(detected) > 2 else None
            if chain is not None:
                # 规则链有界防环：深度上限 + 同链同规则只跑
                # 一次。终局跳过推进水位，不每 tick 重报。
                if chain["parent_depth"] + 1 > MAX_CHAIN_DEPTH:
                    self._record(
                        rule, moment, event_key,
                        "skipped_chain_depth", detail,
                        chain_id=chain["chain_id"],
                        chain_depth=chain["parent_depth"] + 1,
                        parent_execution_id=
                        chain["parent_execution_id"],
                        advance_watermark=True)
                    results.append(base | {
                        "status": "skipped_chain_depth",
                        "event_key": event_key, "detail": detail,
                        "chain_id": chain["chain_id"],
                        "chain_depth": chain["parent_depth"] + 1})
                    continue
                try:
                    visited = self._chain_visited(
                        chain["chain_id"], rule.rule_id)
                except Exception as exc:
                    key = (f"detect_error:"
                           f"{moment.date().isoformat()}")
                    detail_err = _clean_terminal(
                        f"防环查询失败 fail-closed："
                        f"{type(exc).__name__}: {exc}")[:500]
                    self._record(rule, moment, key,
                                 "detect_failed", detail_err)
                    results.append(base | {
                        "status": "detect_failed",
                        "event_key": key, "detail": detail_err})
                    continue
                if visited:
                    self._record(
                        rule, moment, event_key,
                        "skipped_chain_cycle", detail,
                        chain_id=chain["chain_id"],
                        chain_depth=chain["parent_depth"] + 1,
                        parent_execution_id=
                        chain["parent_execution_id"],
                        advance_watermark=True)
                    results.append(base | {
                        "status": "skipped_chain_cycle",
                        "event_key": event_key, "detail": detail,
                        "chain_id": chain["chain_id"],
                        "chain_depth": chain["parent_depth"] + 1})
                    continue
            last = _parse_stamp(rule.last_triggered_at)
            if last and (moment - last).total_seconds() \
                    < rule.cooldown_seconds:
                self._record(rule, moment, event_key,
                             "skipped_cooldown", detail)
                results.append(base | {
                    "status": "skipped_cooldown",
                    "event_key": event_key, "detail": detail})
                continue
            try:
                today = self._today_count(rule.rule_id, moment)
            except Exception as exc:
                key = f"detect_error:{moment.date().isoformat()}"
                detail_err = _clean_terminal(
                    f"日计数查询失败 fail-closed："
                    f"{type(exc).__name__}: {exc}")[:500]
                self._record(rule, moment, key, "detect_failed",
                             detail_err)
                results.append(base | {
                    "status": "detect_failed",
                    "event_key": key, "detail": detail_err})
                continue
            if today >= rule.daily_limit:
                self._record(rule, moment, event_key,
                             "skipped_daily_limit", detail)
                results.append(base | {
                    "status": "skipped_daily_limit",
                    "event_key": event_key, "detail": detail})
                continue
            if executed >= MAX_TICK_EXECUTIONS:
                # tick 上限跳过落库去重（同事件只记一次），
                # 不推进水位，下一 tick 仍可触发。
                self._record(rule, moment, event_key,
                             "skipped_tick_cap", detail)
                results.append(base | {
                    "status": "skipped_tick_cap",
                    "event_key": event_key, "detail": detail})
                continue
            try:
                execution_id, chain_id, chain_depth = self._claim(
                    rule, event_key, detail, chain, moment)
            except (RuleError, TypeError, ValueError) as exc:
                key = f"invalid:{moment.date().isoformat()}"
                detail_err = _clean_terminal(str(exc))[:500]
                self._record(rule, moment, key, "rejected_invalid",
                             detail_err)
                if isinstance(exc, _CorruptState):
                    self._raise_corrupt_alert(
                        rule, detail_err, moment)
                results.append(base | {
                    "status": "rejected_invalid",
                    "event_key": key, "detail": detail_err})
                continue
            if execution_id is None:
                skip_status = chain_id  # 认领失败原因状态
                if skip_status in ("skipped_chain_cycle",):
                    self._record(
                        rule, moment, event_key, skip_status,
                        detail, chain_id=chain["chain_id"],
                        chain_depth=chain_depth,
                        parent_execution_id=
                        chain["parent_execution_id"],
                        advance_watermark=True)
                elif skip_status.startswith("skipped"):
                    self._record(rule, moment, event_key,
                                 skip_status, detail)
                results.append(base | {
                    "status": skip_status,
                    "event_key": event_key, "detail": detail})
                continue
            executed += 1
            try:
                outcome, status = self._execute_action(
                    rule, event_key, detail, moment)
            except Exception as exc:  # 动作失败不拖垮其余规则
                outcome = _clean_terminal(
                    f"{type(exc).__name__}: {exc}")[:500]
                status = "failed"
            finalized = self._finalize(
                rule, execution_id, event_key, status,
                f"{detail} → {outcome}", chain_id, chain_depth,
                chain["parent_execution_id"] if chain else None,
                moment)
            if not finalized:
                outcome = (f"{outcome}（finalize 失败，pending "
                           "认领账本保留，事件不重放）")[:500]
            results.append(base | {
                "status": status, "event_key": event_key,
                "detail": detail, "outcome": outcome,
                "execution_id": execution_id,
                "chain_id": chain_id, "chain_depth": chain_depth})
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
                Path(db_path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True)) as db:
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
                    "rowid DESC LIMIT 10")]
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
        # 全部插值剥离 ANSI/C0，防库中损坏/恶意文本终端注入。
        lines.append(_clean_terminal(
            f"- {rule.get('name')}({rule.get('rule_id')}) [{state}] "
            f"当 {rule.get('event_type')} "
            f"{json.dumps(rule.get('condition') or {}, ensure_ascii=False)} "
            f"则 {rule.get('action_type')} "
            f"{json.dumps(rule.get('params') or {}, ensure_ascii=False)}"
            f" · 冷却 {rule.get('cooldown_seconds')}s"
            f" · 每日上限 {rule.get('daily_limit')}"
            f" · 已触发 {rule.get('trigger_count', 0)} 次"))
    executions = data.get("executions") or []
    if executions:
        lines.append("最近执行：")
        for item in executions[:5]:
            lines.append(_clean_terminal(
                f"- {str(item.get('at') or '')[:19]} "
                f"[{item.get('status')}] "
                f"{str(item.get('detail') or '')[:160]}"))
    return "\n".join(lines)
