"""智能体本地对话入口（规则理解 + 复合任务服务，全离线）。

自然语言输入先经确定性规则路由（Mock 理解层）：识别领域角色与
只读工具，交给 CompositeAgentService 分解/执行/审计/沉淀记忆。
真实模型接入后只替换理解层（route_task），执行与安全门不变：
写意图一律拒绝自动执行（走人工审批门）、未启用专业智能体只给
规划状态、OKX/模拟交易不在对话层开启。

本地 CLI 显式调用时，engineering 执行器以会话级最小权限启用
（仅 project.read，内存覆盖、不改 config/agents.json 持久配置）；
其余智能体保持注册表状态。任务历史落 data/agent_state.sqlite3，
供仪表盘与 /tasks 查询。

v0.4 本地模型接入：显式 enable_local_model（CLI --enable-local）
才连本机 Ollama 做对话（/ask）、产出总结（执行后自动）与审查
建议（/review）；默认 Mock 且回复如实标注模型来源。模型输出
经净化/结构校验后仅作建议，永不构成授权、不覆盖审计结论。
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from .agent_core import (
    AgentMemoryStore, CompositeAgentService, CoordinationAudit,
    MultiAgentCoordinator,
)
from .agent_improvement import (
    ImprovementEngine, ImprovementStore, collect_evaluation,
    format_evaluation)
from .agent_runtime import AgentRuntime, SafePlanningAgent
from .agent_scheduler import AgentScheduler, ScheduledJob
from .automation_rules import (
    RuleEngine, RuleError, collect_rules, format_rules)
from .conversation import (
    Clarification, ConversationStore, build_from_clarification_answer,
    detect_clarification, detect_negation, is_repeat_request,
    is_task_recall, resolve_references,
    split_compound_detailed, suggest_next_steps)
from .nlu import extract_entities, normalize_text
from .data_backup import collect_backups, create_backup
from .knowledge_base import KnowledgeBase
from .local_assistant import (
    MAX_SUMMARIZE_INPUT_CHARS, LocalAssistant, build_local_assistant)
from .semantic_search import hybrid_search
from .observability import (AlertStore, collect_alerts,
                            collect_health, format_health)
from .orchestrator import DOMAIN_AGENT
from .plugins import (
    PluginError, PluginUsageStore, collect_plugins, enabled_plugins,
    plugin_tool_owners, plugin_tool_registrations)
from .readonly_agent_loop import (
    READONLY_TOOL_IDS, ReadOnlyAgentLoop,
    create_offline_readonly_tool_gateway,
)
from .registry import load_registry
from .skills import (
    SkillError, SkillRunner, load_skill_state, load_skills, match_skill,
    match_skill_with_hits, skill_content_hash, skill_enabled,
)
from .specialist_collaboration import (
    CollaborationError, CollaborationPipeline, load_pipeline_template)
from .task_queue import QueuedTask, TaskQueue

ROOT = Path(__file__).resolve().parents[2]
MAX_INPUT_CHARS = 4000

# 领域关键词 -> orchestrator 领域。顺序即优先级：写意图与交易先拦。
_WRITE_WORDS = ("写文件", "写入", "修改文件", "改代码", "改文件",
                "删除", "新建文件", "创建文件", "覆盖", "编辑文件",
                "保存到文件", "write file", "delete ")
_QUANT_WORDS = ("btc", "eth", "okx", "行情", "交易", "下单", "做多",
                "做空", "回测", "k线", "k 线", "合约", "仓位")
_COMPUTER_WORDS = ("打开应用", "点击", "鼠标", "键盘", "桌面操作",
                   "自动化操作电脑")
_BUSINESS_WORDS = ("营销", "文案", "商业", "运营", "推广")
_INTEL_WORDS = ("新闻", "情报", "舆情", "全球动态")
_AUDIT_WORDS = ("审计", "复核", "安全检查", "审查")
_ENGINEERING_WORDS = ("代码", "文件", "目录", "项目", "测试", "git",
                      "系统", "搜索", "查找", "读取", "查看", "巡检",
                      "状态", "结构", "readme", "grep", "配置")
_GREETINGS = {"你好", "您好", "hi", "hello", "在吗", "兄弟"}
# 路径正则须线性：目录层数/每段长度/点分段数全部有界，防长串
# "a/a/a/…" 或 "aaaa…" 无扩展名时二次方回溯（ReDoS）。
_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])((?:[A-Za-z0-9_-]{1,64}/){0,8}"
    r"[A-Za-z0-9_-]{1,64}(?:\.[A-Za-z0-9_-]{1,32}){0,4}"
    r"\.(?:md|py|json|toml|txt|yaml|yml|ini|cfg|csv|log))"
    r"(?![A-Za-z0-9_.-])")
_DIR_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])((?:src|tests|docs|config|tools|data)"
    r"(?:/[A-Za-z0-9_-]{1,64}){0,8}/?)(?![A-Za-z0-9_.-])")
_QUOTED_RE = re.compile(r"[「\"'“]([^」\"'”]{1,120})[」\"'”]")
_URL_RE = re.compile(r"https://[^\s，。；;）)]+")
_KNOWLEDGE_WORDS = ("知识库", "查资料", "查一下资料", "根据资料",
                    "根据知识", "资料里", "知识检索")
_FETCH_WORDS = ("抓取", "抓一下", "获取网页", "打开网页", "fetch")


@dataclass(frozen=True)
class RoutedTask:
    goal: str
    domain: str
    routed_agent: str       # 规则路由到的角色智能体
    executor_agent: str     # 实际只读执行器（engineering）
    tool_id: str | None     # None = 不执行（问候/写意图/未启用领域）
    arguments: dict[str, Any]
    action: str             # execute | greet | blocked_write | planned_only
    reason: str
    normalized_goal: str = ""   # 口语/错别字归一后的任务文本
    nlu_notes: tuple = ()       # 理解层说明（透明展示）


def _extract_path(text: str) -> str | None:
    match = _PATH_RE.search(text)
    if match:
        return match.group(1)
    if "readme" in text.casefold():
        return "README.md"
    match = _DIR_RE.search(text)
    if match:
        return match.group(1).rstrip("/")
    return None


def _extract_query(text: str) -> str | None:
    match = _QUOTED_RE.search(text)
    if match:
        return match.group(1).strip()
    for marker in ("包含", "关键词", "grep", "搜索", "查找", "找一下"):
        idx = text.casefold().find(marker)
        if idx >= 0:
            rest = text[idx + len(marker):].strip(" ：:的")
            token = re.split(r"[\s，。；;]+", rest)[0] if rest else ""
            if token:
                return token[:120]
    return None


def _route_task_inner(text: str) -> RoutedTask:
    """确定性规则理解层：领域路由 + 只读工具选择。"""
    if not isinstance(text, str):
        raise ValueError("task text must be a string")
    goal = text.strip()
    if not goal:
        raise ValueError("task text must not be empty")
    if len(goal) > MAX_INPUT_CHARS:
        raise ValueError("task text exceeds size limit")
    # 理解层归一：口语同义词+错别字纠正后再路由；代码/插件
    # 指令的载荷是字面量，不归一。goal 保留用户原文。
    if re.match(r"^(?:运行代码|执行代码|跑代码|run code|"
                r"字数统计|统计字数|提取关键词|关键词提取)\s*[:：]",
                goal, re.I):
        normalized, nlu_notes = goal, []
    else:
        normalized, nlu_notes = normalize_text(goal)
    routed = _route_normalized(goal, normalized)
    # 内层一次归一的结果直接带回，避免 wrapper 重算一遍
    # （normalize 是 route_task 的主要成本，见 PERFORMANCE_R1）。
    return replace(routed, normalized_goal=normalized,
                   nlu_notes=tuple(nlu_notes))


def _route_normalized(goal: str, normalized: str) -> RoutedTask:
    lowered = normalized.casefold()
    if lowered in _GREETINGS:
        return RoutedTask(goal, "general", "commander", "engineering",
                          None, {}, "greet", "问候，不执行任务")
    code_match = re.match(
        r"^(?:运行代码|执行代码|跑代码|run code)\s*[:：]\s*(.+)$",
        goal, re.S | re.I)
    if code_match:
        return RoutedTask(
            goal, "engineering", "engineering", "engineering",
            "code.run", {"code": code_match.group(1).strip()[:4000]},
            "execute",
            "代码沙箱执行（AST allowlist+隔离子进程，需显式开启）"
            "→ 审计员复核")
    test_match = re.match(
        r"^(?:跑测试|运行测试|run tests?)\s*[:：]?\s*"
        r"(tests/test_[A-Za-z0-9_]+\.py)\s*$", goal, re.I)
    if test_match:
        return RoutedTask(
            goal, "engineering", "engineering", "engineering",
            "test.run", {"path": test_match.group(1)}, "execute",
            "沙箱运行项目测试（白名单 tests/，需显式开启）"
            "→ 审计员复核")
    plugin_match = re.match(
        r"^(字数统计|统计字数|提取关键词|关键词提取|情感分析|文本摘要|"
        r"数值统计|数学计算|计算)\s*[:：]\s*(.+)$",
        goal, re.S)
    if plugin_match:
        # 内置插件工具；插件未启用时闭环直接拦截，提示用
        # tools/plugins.py enable <名称> 显式启用（依赖先启用）。
        text_arg = plugin_match.group(2).strip()[:4000]
        verb = plugin_match.group(1)
        plugin_routes = {
            "字数统计": ("text.word_count", {"text": text_arg},
                         "text_tools 字数统计"),
            "统计字数": ("text.word_count", {"text": text_arg},
                         "text_tools 字数统计"),
            "提取关键词": ("text.keywords",
                           {"text": text_arg, "limit": 10},
                           "text_tools 关键词提取"),
            "关键词提取": ("text.keywords",
                           {"text": text_arg, "limit": 10},
                           "text_tools 关键词提取"),
            "情感分析": ("text.sentiment", {"text": text_arg},
                         "text_analysis 情感分析（依赖 text_tools）"),
            "文本摘要": ("text.summarize",
                         {"text": text_arg, "max_sentences": 3},
                         "text_analysis 抽取式摘要（依赖 text_tools）"),
            "数值统计": ("math.statistics", {"text": text_arg},
                         "math_tools 数值统计"),
            "数学计算": ("math.evaluate",
                         {"expression": text_arg[:500]},
                         "math_tools 表达式安全求值"),
            "计算": ("math.evaluate", {"expression": text_arg[:500]},
                     "math_tools 表达式安全求值"),
        }
        tool_id, arguments, label = plugin_routes[verb]
        return RoutedTask(
            goal, "engineering", "engineering", "engineering",
            tool_id, arguments, "execute",
            f"插件 {label}（只读纯计算，插件需显式启用）→ 审计员复核")
    format_match = re.match(
        r"^(?:格式转换|转换格式)\s+"
        r"(json|yaml|csv)\s*(?:转|到|->|→)\s*(json|yaml|csv)"
        r"\s*[:：]\s*(.+)$", goal, re.S | re.I)
    if format_match:
        return RoutedTask(
            goal, "engineering", "engineering", "engineering",
            "format.convert",
            {"text": format_match.group(3).strip()[:4000],
             "from_format": format_match.group(1).lower(),
             "to_format": format_match.group(2).lower()},
            "execute",
            "插件 format_tools 格式转换（只读纯计算，插件需显式"
            "启用）→ 审计员复核")
    if any(w in lowered for w in ("生成报告", "出报告", "写报告",
                                  "汇总报告", "platform report")):
        return RoutedTask(
            goal, "engineering", "commander", "engineering",
            "report.generate", {}, "report",
            "汇总任务/评估/回测生成 Markdown 报告，"
            "写入经写审批门（始终允许范围内自动执行）")
    doc_path = _extract_path(normalized)
    if doc_path and doc_path.lower().endswith(".csv") and any(
            w in lowered for w in ("分析", "统计", "趋势", "异常",
                                   "analyze", "数据")):
        column_match = re.search(
            r"([A-Za-z_][A-Za-z0-9_]*)\s*列", normalized)
        return RoutedTask(
            goal, "engineering", "engineering", "engineering",
            "data.analyze",
            {"path": doc_path,
             "column": column_match.group(1) if column_match else ""},
            "execute",
            "CSV 数值分析（统计/趋势/异常，只读）→ 审计员复核")
    if doc_path and any(
            w in lowered for w in ("解析", "大纲", "结构", "日志错误",
                                   "错误聚合", "parse")):
        return RoutedTask(
            goal, "engineering", "engineering", "engineering",
            "doc.parse", {"path": doc_path}, "execute",
            "文档结构化解析（只读）→ 审计员复核")
    if any(word in lowered for word in _WRITE_WORDS):
        return RoutedTask(
            goal, "engineering", "engineering", "engineering", None, {},
            "blocked_write",
            "写意图不在对话层自动执行：须提交写请求并经人工审批"
            "（tools/approvals.py），未批准一律不写")
    url_match = _URL_RE.search(normalized)
    if url_match and any(w in lowered for w in _FETCH_WORDS):
        return RoutedTask(
            goal, "intelligence", "global_intelligence", "engineering",
            "web.fetch", {"url": url_match.group(0)}, "execute",
            "网页只读抓取（allowlist+SSRF 防护，transport 需显式开启）"
            "→ 审计员复核")
    for words, domain in ((_QUANT_WORDS, "quant"),
                          (_COMPUTER_WORDS, "computer"),
                          (_BUSINESS_WORDS, "business"),
                          (_INTEL_WORDS, "intelligence")):
        if any(word in lowered for word in words):
            agent = DOMAIN_AGENT[domain]
            return RoutedTask(
                goal, domain, agent, "engineering", None, {},
                "planned_only",
                f"已路由到 {agent}，该专业智能体当前未启用，"
                "只规划不执行（交易/外部能力需单独批准开启）")
    audit_focus = any(word in lowered for word in _AUDIT_WORDS)
    path = _extract_path(normalized)
    if "git" in lowered:
        tool, args = "project.git_status", {"path": ""}
    elif any(w in lowered for w in ("系统信息", "电脑配置", "系统状态",
                                    "cpu", "磁盘")):
        tool, args = "project.system_info", {}
    elif any(w in lowered for w in ("测试结果", "test result")) \
            and path:
        tool, args = "project.read_test_result", {"path": path}
    elif any(w in lowered for w in ("grep", "包含", "关键词")):
        query = _extract_query(normalized)
        if query:
            tool, args = "project.grep_files", \
                {"query": query, "path": "src"}
        else:
            tool, args = "project.list_directory", {"path": ""}
    elif any(w in lowered for w in ("搜索文件", "查找文件", "找文件",
                                    "glob")):
        pattern = _extract_query(normalized) or "*.py"
        if "*" not in pattern and "." not in pattern:
            pattern = f"*{pattern}*"
        tool, args = "project.search_files", \
            {"pattern": pattern, "path": ""}
    elif path and "." in Path(path).name:
        tool, args = "project.read_text", {"path": path}
    elif path:
        tool, args = "project.list_directory", {"path": path}
    elif any(w in lowered for w in ("巡检", "健康检查", "项目状态",
                                    "状态检查")):
        tool, args = "project.list_directory", {"path": ""}
    elif any(w in lowered for w in _ENGINEERING_WORDS) or audit_focus:
        tool, args = "project.list_directory", {"path": ""}
    else:
        # 通用任务：总经理接单，以项目目录只读巡检作为可执行落点。
        tool, args = "project.list_directory", {"path": ""}
    domain = "engineering" if any(
        w in lowered for w in _ENGINEERING_WORDS) or audit_focus \
        else "general"
    routed = "safety_supervisor" if audit_focus else DOMAIN_AGENT[domain]
    return RoutedTask(
        goal, domain, routed, "engineering", tool, args, "execute",
        "总经理派单 → engineering 只读执行 → 审计员复核"
        if routed != "engineering" else
        "engineering 只读执行 → 审计员复核")



def route_task(text: str) -> RoutedTask:
    """确定性规则理解层：口语/错别字归一后领域路由+工具选择。"""
    return _route_task_inner(text)

# ------------------------------------------------------------ 任务历史
class AgentTaskStore:
    """对话/定时任务历史（仪表盘最近任务与 /tasks 的数据源）。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_tasks (
                    task_id TEXT PRIMARY KEY, source TEXT NOT NULL,
                    goal TEXT NOT NULL, routed_agent TEXT,
                    executor_agent TEXT, tool_id TEXT,
                    status TEXT NOT NULL, verdict TEXT,
                    summary TEXT NOT NULL, output_preview TEXT NOT NULL,
                    audit_id TEXT, created_at TEXT NOT NULL)
            """)
            db.commit()

    def record(self, *, task_id: str, source: str, goal: str,
               routed_agent: str | None, executor_agent: str | None,
               tool_id: str | None, status: str, verdict: str | None,
               summary: str, output: str = "",
               audit_id: str | None = None,
               now: datetime | None = None) -> None:
        stamp = (now or datetime.now().astimezone()).isoformat()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute(
                "INSERT OR REPLACE INTO agent_tasks VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, source, goal[:1000], routed_agent,
                 executor_agent, tool_id, status, verdict,
                 summary[:2000], output[:2000], audit_id, stamp))
            db.commit()

    def recent(self, limit: int = 10) -> list[dict]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be within [1, 100]")
        with closing(sqlite3.connect(self.db_path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(
                "SELECT * FROM agent_tasks ORDER BY created_at DESC, "
                "task_id DESC LIMIT ?", (limit,))]

    def count(self) -> int:
        with closing(sqlite3.connect(self.db_path)) as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM agent_tasks").fetchone()[0])


def pending_approvals(data_dir: Path) -> dict:
    """只读查看审批队列（不创建 DB、不做决定）。

    R9 A-M1：pending 走 COUNT(*) 与 recent 列表（LIMIT 20）
    分离，30 条不再只报 20，截断 truncated 明示；库损坏/
    不可读 pending=None + error，绝不填 0 冒充队列为空。
    """
    db_path = Path(data_dir) / "approvals.sqlite3"
    if not db_path.is_file():
        if db_path.exists() or db_path.is_symlink():
            return {"queue_exists": True, "pending": None,
                    "requests": [], "truncated": False,
                    "error": "NotRegularFile"}
        return {"queue_exists": False, "pending": 0,
                "requests": [], "truncated": False}
    try:
        with closing(sqlite3.connect(
                db_path.expanduser().resolve().as_uri() + "?mode=ro",
                uri=True, timeout=2.0)) as db:
            db.row_factory = sqlite3.Row
            columns = {r[1] for r in db.execute(
                "PRAGMA table_info(write_requests)")}
            if not columns:
                return {"queue_exists": False, "pending": 0,
                        "requests": [], "truncated": False}
            total = int(db.execute(
                "SELECT COUNT(*) FROM write_requests "
                "WHERE status='pending'").fetchone()[0])
            def col(name, expr):
                return expr if name in columns else f"NULL AS {name}"
            rows = db.execute(
                "SELECT request_id, agent_id, substr(path,1,300) AS path,"
                " substr(summary,1,500) AS summary, status, expires_at, "
                + col("created_at", "created_at") + ", "
                + col("content_sha256", "content_sha256") + ", "
                + col("base_sha256", "base_sha256") + ", "
                + col("diff_preview",
                      "substr(diff_preview,1,8000) AS diff_preview")
                + " FROM write_requests WHERE status='pending' "
                "ORDER BY created_at LIMIT 20").fetchall()
    except sqlite3.Error as exc:
        return {"queue_exists": True, "pending": None,
                "requests": [], "truncated": False,
                "error": type(exc).__name__}
    return {"queue_exists": True, "pending": total,
            "requests": [dict(r) for r in rows],
            "truncated": total > len(rows)}


# ------------------------------------------------------------ 对话服务
@dataclass(frozen=True)
class ChatReply:
    task_id: str
    action: str
    status: str
    routed_agent: str
    tool_id: str | None
    verdict: str | None
    summary: str
    output: str
    audit_id: str | None
    recalled_memories: int = 0
    suggestions: tuple = ()          # 主动下一步建议（仅提示）
    clarification: str | None = None  # 待用户回答的澄清问题
    # 本轮模型来源：默认规则/Mock 未调用模型；本地模型实际参与
    # 对话/总结时为 ollama_local，降级时 mock_fallback 如实标注。
    model_source: str = "mock_fallback"
    model_label: str = "Mock 规则理解（本轮未调用模型）"
    # 命中技能时实际执行的技能步数（目标预算按实计量）。
    skill_steps: int = 0

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id, "action": self.action,
            "status": self.status, "routed_agent": self.routed_agent,
            "tool_id": self.tool_id, "verdict": self.verdict,
            "summary": self.summary, "output": self.output,
            "audit_id": self.audit_id,
            "recalled_memories": self.recalled_memories,
            "suggestions": list(self.suggestions),
            "clarification": self.clarification,
            "model_source": self.model_source,
            "model_label": self.model_label,
            "skill_steps": self.skill_steps,
        }

    def render(self) -> str:
        lines = [
            f"[路由] {self.routed_agent}"
            + (f" · 工具 {self.tool_id}" if self.tool_id else "")
            + f" · 状态 {self.status}"
            + (f" · 审计 {self.verdict}" if self.verdict else ""),
            f"[模型] {self.model_label}",
            self.summary,
        ]
        if self.recalled_memories:
            lines.append(f"（召回 {self.recalled_memories} 条相关记忆）")
        if self.output:
            preview = self.output
            if len(preview) > 3000:
                preview = preview[:3000] + "\n…（产出已截断）"
            lines.append("--- 产出 ---")
            lines.append(preview)
        if self.audit_id:
            lines.append(f"审计记录: {self.audit_id}")
        if self.suggestions:
            lines.append("下一步建议：")
            lines += [f"- {item}" for item in self.suggestions]
        return "\n".join(lines)


class AgentChatService:
    """本地对话服务：命令 + 自然语言任务 + 定时巡检执行入口。"""

    def __init__(self, *, root: Path, data_dir: Path,
                 registry_path: Path,
                 enable_session_executor: bool = True,
                 enable_web_fetch: bool = False,
                 enable_code_sandbox: bool = False,
                 enable_local_model: bool = False,
                 local_model: str = "llama3.1",
                 local_model_transport=None,
                 session_id: str = "default"):
        self.root = Path(root)
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.registry_path = Path(registry_path)
        self.config_agents = load_registry(self.registry_path)
        self.runtime = AgentRuntime(self.registry_path)
        # 插件：仅显式启用且清单校验通过的插件工具注册进闭环；
        # 清单/状态损坏 fail-closed（全部不启用，不拖垮对话入口）。
        try:
            self.enabled_plugin_list = enabled_plugins(
                self.root / "plugins", data_dir=self.data_dir)
            self.plugin_tools = plugin_tool_registrations(
                self.enabled_plugin_list)
            self.plugin_error = None
        except PluginError as exc:
            self.enabled_plugin_list = ()
            self.plugin_tools = ()
            self.plugin_error = type(exc).__name__
        plugin_capabilities = tuple(sorted({
            spec.capability for spec, _ref in self.plugin_tools}))
        self.session_executor_enabled = False
        if enable_session_executor:
            engineering = self.runtime.agents.get("engineering")
            if engineering is not None:
                # 会话级最小权限覆盖：只读执行，不改持久配置，
                # 不授予 project.write/okx/paper 任何能力；插件
                # 能力仅授予已启用插件声明的白名单能力。
                permissions = ("project.read",) \
                    + (("web.read",) if enable_web_fetch else ()) \
                    + (("code.run", "tests.run")
                       if enable_code_sandbox else ()) \
                    + plugin_capabilities
                self.runtime.agents["engineering"] = replace(
                    engineering, enabled=True,
                    permissions=permissions)
                self.runtime.handlers["engineering"] = SafePlanningAgent()
                self.session_executor_enabled = True
        self.memory = AgentMemoryStore(
            self.data_dir / "agent_memory.sqlite3")
        self.coord_audit = CoordinationAudit(
            self.data_dir / "coordination_audit.sqlite3")
        self.coordinator = MultiAgentCoordinator(
            self.runtime, self.coord_audit)
        self.enable_web_fetch = enable_web_fetch is True
        self.enable_code_sandbox = enable_code_sandbox is True
        # 本地模型助手：默认禁用=Mock 降级不连接；显式启用才连
        # 本机 Ollama 回环。transport 注入仅供测试假传输。
        self.enable_local_model = enable_local_model is True
        self.assistant: LocalAssistant = build_local_assistant(
            transport_enabled=self.enable_local_model,
            model=local_model, transport=local_model_transport)
        gateway = create_offline_readonly_tool_gateway(
            audit_database=self.data_dir / "tool_audit.sqlite3",
            agents=self.runtime.agents,
            # R8 H2: 工具读根绑定服务根（沙箱验收/演练时只读
            # 沙箱，正常运行 root=真实根行为不变）。
            project_root=self.root,
            enable_web_fetch=self.enable_web_fetch,
            enable_code_sandbox=self.enable_code_sandbox,
            plugin_tools=self.plugin_tools)
        self.loop = ReadOnlyAgentLoop(
            agent_runtime=self.runtime, tool_gateway=gateway,
            enable_web_fetch=self.enable_web_fetch,
            enable_code_sandbox=self.enable_code_sandbox,
            plugin_tools=self.plugin_tools,
            plugin_usage_store=PluginUsageStore(self.data_dir),
            plugin_tool_owners=plugin_tool_owners(
                self.enabled_plugin_list))
        self.knowledge = KnowledgeBase(
            self.data_dir / "knowledge.sqlite3")
        self.improvement = ImprovementEngine(
            ImprovementStore(self.data_dir / "agent_state.sqlite3"),
            memory=self.memory)
        self.composite = CompositeAgentService(
            runtime=self.runtime, readonly_loop=self.loop,
            memory=self.memory, coordinator=self.coordinator,
            improvement=self.improvement)
        self.tasks = AgentTaskStore(self.data_dir / "agent_state.sqlite3")
        self.scheduler = AgentScheduler(
            self.data_dir / "agent_state.sqlite3")
        self.queue = TaskQueue(self.data_dir / "agent_state.sqlite3")
        self.rules = RuleEngine(
            self.data_dir / "agent_state.sqlite3",
            root=self.root, data_dir=self.data_dir)
        self.skills_dir = self.root / "skills"
        self.all_skills: dict = {}
        self.skills: dict = {}
        self.disabled_skills: dict = {}
        self._refresh_skills()
        self.skill_runner = SkillRunner(
            self.composite, improvement=self.improvement,
            enabled_check=self._skill_currently_enabled)
        # 多智能体协作：专长路由 + 研究→执行→审计流水线；模板
        # 文件损坏时回退内置模板，不拖垮对话入口。
        try:
            pipeline_template = load_pipeline_template(
                self.root / "pipelines" / "research_execute_audit.json")
        except CollaborationError:
            from .specialist_collaboration import DEFAULT_TEMPLATE
            pipeline_template = DEFAULT_TEMPLATE
        self.collaboration = CollaborationPipeline(
            runtime=self.runtime, composite=self.composite,
            memory=self.memory, coordinator=self.coordinator,
            template=pipeline_template)
        # 多轮对话上下文：同 session_id 跨进程恢复（指代/待澄清）。
        self.conversation_store = ConversationStore(
            self.data_dir / "agent_state.sqlite3")
        self.context = self.conversation_store.load(session_id)

    # ------------------------------------------------------ 技能快照
    def _refresh_skills(self) -> None:
        """执行前重读技能与启用状态复验（防长驻快照过期）。

        技能文件数与状态文件都很小，每次匹配前全量重读解析
        （等价于内容哈希复验），坏包/坏状态 fail-closed 全禁用，
        不拖垮对话入口。高风险与新装技能默认禁用须显式
        enable；standard 内置技能默认启用。
        """
        try:
            all_skills = load_skills(self.skills_dir)
            skill_state = load_skill_state(self.data_dir)
        except SkillError:
            self.all_skills = {}
            self.skills = {}
            self.disabled_skills = {}
            return
        self.all_skills = all_skills
        self.skills = {name: skill
                       for name, skill in all_skills.items()
                       if skill_enabled(name, skill_state, skill)}
        self.disabled_skills = {
            name: skill for name, skill in all_skills.items()
            if name not in self.skills}

    def _skill_currently_enabled(self, skill) -> bool:
        """SkillRunner 启用复验：按当前文件/状态判定且内容未变。"""
        try:
            current = load_skills(self.skills_dir).get(skill.name)
            if current is None or skill_content_hash(current) \
                    != skill_content_hash(skill):
                return False
            state = load_skill_state(self.data_dir)
        except SkillError:
            return False
        return skill_enabled(skill.name, state, current)

    # ------------------------------------------------------ 自然语言
    def handle_text(self, text: str, *, source: str = "chat") -> ChatReply:
        """对话理解层：澄清回答→否定/取消→复合拆分→指代消解→执行。

        非 chat 来源（目标步进等）绕过理解层直达执行，保持确定性；
        安全门在 _handle_single 内不变，建议永不自动执行。
        """
        if not isinstance(text, str):
            raise ValueError("task text must be a string")
        stripped = text.strip()
        if source != "chat":
            return self._handle_single(text, source=source)
        if not stripped:
            raise ValueError("task text must not be empty")
        if len(stripped) > MAX_INPUT_CHARS:
            raise ValueError("task text exceeds size limit")
        ctx = self.context
        # 1) 待澄清：本轮输入先当作回答（取消则清掉待澄清）。
        if ctx.pending_clarification \
                and not isinstance(ctx.pending_clarification, dict):
            ctx.pending_clarification = None  # 坏状态降级，不崩溃
        if ctx.pending_clarification:
            pending = ctx.pending_clarification
            negation = detect_negation(stripped)
            if negation and negation.kind == "cancel":
                ctx.pending_clarification = None
                return self._finish_turn(
                    stripped, self._cancelled_reply(
                        "已取消刚才的待澄清问题，没有执行任何任务。"))
            built = build_from_clarification_answer(pending, stripped)
            remaining = pending.get("remaining_segments")
            if not isinstance(remaining, list) or not all(
                    isinstance(item, str) for item in remaining):
                remaining = []
            remaining = remaining[:5]
            ctx.pending_clarification = None
            if built:
                reply = self._handle_conversation_text(built, source)
                reply = replace(
                    reply, summary="（已按你的补充理解）"
                    + reply.summary)
                if remaining and reply.status == "completed" \
                        and not reply.clarification:
                    rest = self._handle_conversation_text(
                        "；".join(remaining), source)
                    reply = replace(
                        rest, summary=reply.summary
                        + "\n（继续复合指令剩余步骤）"
                        + rest.summary,
                        output=(reply.output + "\n\n" + rest.output)
                        .strip())
                return self._finish_turn(stripped, reply)
            # 拼不出完整指令：当作新指令继续理解，不死等。
        return self._finish_turn(
            stripped, self._handle_conversation_text(stripped, source))

    # 理解层递归（否定后段/重复上一个/复合子指令）深度上限：
    # last_goal 被篡改成「再来一次」等自引用时防无限递归。
    _MAX_CONVERSATION_DEPTH = 8

    def _handle_conversation_text(self, text: str,
                                  source: str,
                                  _depth: int = 0) -> ChatReply:
        if not isinstance(text, str):
            raise ValueError("task text must be a string")
        if _depth > self._MAX_CONVERSATION_DEPTH:
            return self._cancelled_reply(
                "指令嵌套过深（可能是重复指令自引用），已停止，"
                "没有继续执行。直接把要做的任务发我。")
        ctx = self.context
        # 2) 否定/取消：被否定的动作绝不执行。
        negation = detect_negation(text)
        if negation:
            if negation.kind == "cancel":
                ctx.pending_clarification = None
                return self._cancelled_reply(
                    "好的，已取消，没有执行任何任务。")
            if negation.kind == "negated":
                return self._cancelled_reply(
                    f"收到，不会执行「{negation.negated_part}」。"
                    "需要我做别的直接说。")
            reply = self._handle_conversation_text(
                negation.rest, source, _depth + 1)
            return replace(
                reply, summary=f"（已跳过被否定的"
                f"「{negation.negated_part}」）" + reply.summary)
        # 3) 上一个任务回溯 / 重复执行。
        last_goal = ctx.last_goal if isinstance(ctx.last_goal, str) \
            and ctx.last_goal.strip() else None
        if is_task_recall(text):
            if not last_goal:
                return self._clarification_reply(Clarification(
                    "vague", "我这边还没有上一个任务的记录。"
                    "想让我先做什么？比如「查看项目结构」"
                    "「做一次项目巡检」。", text))
            return ChatReply(
                f"chat-{uuid.uuid4().hex[:12]}", "recall",
                "completed", "commander", ctx.last_tool_id, None,
                f"上一个任务是「{ctx.last_goal}」，"
                f"状态 {ctx.last_status or '未知'}。"
                f"{ctx.last_summary or ''}", "", None)
        if is_repeat_request(text):
            if not last_goal or is_repeat_request(last_goal):
                # 无上一个任务，或上一个任务本身就是重复指令
                # （状态篡改/自引用）：不递归，澄清而非无限循环。
                return self._clarification_reply(Clarification(
                    "vague", "还没有可重复的上一个任务。"
                    "先给我一个任务吧，比如「查看项目结构」。", text))
            reply = self._handle_conversation_text(
                last_goal, source, _depth + 1)
            return replace(
                reply, summary=f"（重复上一个任务"
                f"「{last_goal}」）" + reply.summary)
        # 4) 复合指令：拆分后逐个执行，澄清/失败即停。
        segments = split_compound_detailed(text)
        if len(segments) > 1:
            return self._run_compound(segments, source, text,
                                      _depth=_depth)
        # 5) 指代消解（缺上下文则澄清）。
        resolved, notes, clarification = resolve_references(text, ctx)
        if clarification:
            return self._clarification_reply(clarification)
        # 6) 缺参数澄清（反问而非乱猜）。
        clarification = detect_clarification(resolved)
        if clarification:
            return self._clarification_reply(clarification)
        reply = self._handle_single(resolved, source=source)
        if notes:
            reply = replace(
                reply, summary="（已根据上下文理解："
                + "；".join(notes) + "）" + reply.summary)
        return self._post_process(reply, resolved)

    def _run_compound(self, segments: list, source: str,
                      original: str = "",
                      _depth: int = 0) -> ChatReply:
        # segments 可为 CompoundSegment 或旧式字符串，统一成文本+依赖。
        detailed = [
            seg if hasattr(seg, "text") else type(
                "Seg", (), {"text": seg, "connector": "",
                            "depends_on_previous": False})()
            for seg in segments]
        replies = []
        truncated = len(detailed) > 5
        for index, segment in enumerate(detailed[:5]):
            if segment.depends_on_previous and replies and \
                    replies[-1][1].status not in (
                        "completed", "cancelled", "queued",
                        "scheduled"):
                # 依赖上一步产出：上一步没成功就不跑这步，不伪造。
                replies.append((segment.text, self._cancelled_reply(
                    "依赖上一步结果，上一步未完成，本步跳过。")))
                break
            reply = self._handle_conversation_text(
                segment.text, source, _depth + 1)
            replies.append((segment.text, reply))
            if reply.clarification:
                # 剩余步骤挂到待澄清上，回答后自动续跑。
                if self.context.pending_clarification is not None:
                    self.context.pending_clarification[
                        "remaining_segments"] = [
                            seg.text
                            for seg in detailed[index + 1:5]]
                break
            if reply.status == "failed":
                break
        statuses = [r.status for _, r in replies]
        if any(r.clarification for _, r in replies):
            status = "needs_clarification"
        elif all(s in ("completed", "cancelled", "queued",
                       "scheduled") for s in statuses):
            status = "completed"
        else:
            status = "partial"
        lines = [f"复合指令拆为 {len(detailed)} 步，"
                 f"已执行 {len(replies)} 步："]
        for index, (segment, reply) in enumerate(replies, 1):
            lines.append(f"{index}. 「{segment}」→ {reply.status}"
                         f"：{reply.summary[:200]}")
        if truncated:
            lines.append("（子指令超过 5 步上限，其余未执行，"
                         "请分开发我）")
        if status == "needs_clarification":
            lines.append("下一步需要你补充信息，回答后我继续剩余步骤。")
        # 上一个任务记整条复合指令，「再来一次」可整条重跑。
        self.context.last_goal = original or "；".join(
            seg.text for seg in detailed)
        self.context.last_status = status
        last = replies[-1][1]
        output = "\n\n".join(
            f"--- 第 {i} 步产出 ---\n{r.output}"
            for i, (_, r) in enumerate(replies, 1) if r.output)
        return ChatReply(
            f"chat-{uuid.uuid4().hex[:12]}", "compound", status,
            "commander", last.tool_id, last.verdict,
            "\n".join(lines), output, last.audit_id,
            recalled_memories=sum(
                r.recalled_memories for _, r in replies),
            suggestions=last.suggestions,
            clarification=last.clarification)

    def _clarification_reply(self, clarification) -> ChatReply:
        self.context.pending_clarification = {
            "kind": clarification.kind,
            "question": clarification.question,
            "original_text": clarification.original_text}
        return ChatReply(
            f"chat-{uuid.uuid4().hex[:12]}", "clarify",
            "needs_clarification", "commander", None, None,
            clarification.question, "", None,
            clarification=clarification.question)

    def _cancelled_reply(self, summary: str) -> ChatReply:
        return ChatReply(
            f"chat-{uuid.uuid4().hex[:12]}", "cancelled",
            "cancelled", "commander", None, None, summary, "", None)

    def _post_process(self, reply: ChatReply,
                      resolved_text: str) -> ChatReply:
        """更新上下文实体并生成主动建议（仅提示，不执行）。"""
        ctx = self.context
        routed = route_task(resolved_text)
        path = routed.arguments.get("path") or _extract_path(
            resolved_text)
        if path and "." in Path(path).name:
            ctx.last_path = path
            parent = str(Path(path).parent).replace("\\", "/")
            if parent and parent != ".":
                ctx.last_dir = parent
        elif path:
            ctx.last_dir = path
        if routed.arguments.get("query"):
            ctx.last_query = str(routed.arguments["query"])
        if reply.action not in ("greet",):
            ctx.last_goal = resolved_text
            ctx.last_tool_id = reply.tool_id
            ctx.last_task_id = reply.task_id
            ctx.last_status = reply.status
            ctx.last_summary = reply.summary
        try:
            approvals = pending_approvals(
                self.data_dir)["pending"] or 0
        except Exception:
            approvals = 0
        try:
            alerts = collect_alerts(
                self.data_dir)["unacknowledged"] or 0
        except Exception:
            alerts = 0
        suggestions = suggest_next_steps(
            status=reply.status, action=reply.action,
            tool_id=reply.tool_id, pending_approvals=approvals,
            unack_alerts=alerts, last_path=ctx.last_path)
        return replace(reply, suggestions=tuple(suggestions))

    def _finish_turn(self, user_text: str,
                     reply: ChatReply) -> ChatReply:
        ctx = self.context
        ctx.turn_count += 1
        try:
            self.conversation_store.record_turn(
                ctx, role="user", text=user_text,
                task_id=reply.task_id, tool_id=reply.tool_id,
                status=reply.status)
            self.conversation_store.record_turn(
                ctx, role="assistant", text=reply.summary,
                task_id=reply.task_id, tool_id=reply.tool_id,
                status=reply.status)
            self.conversation_store.save(ctx)
        except Exception:
            pass  # 上下文持久化失败不拖垮对话本身
        return reply

    def _handle_single(self, text: str, *, source: str = "chat") -> ChatReply:
        routed = route_task(text)
        task_id = f"chat-{uuid.uuid4().hex[:12]}"
        if routed.action == "greet":
            return ChatReply(
                task_id, "greet", "completed", routed.routed_agent,
                None, None,
                "你好，兄弟。我是轩哥AI智能体平台的本地对话入口。"
                "直接说任务（如「查看项目结构」「读取 README.md」"
                "「搜索包含 Guardian 的文件」），或用 /help 看命令。",
                "", None)
        # 实体（时间/优先级/数量/排队）只在对话入口生效；队列/
        # 调度回放时 payload 已是剥掉实体词的任务，不重复排期。
        entities = extract_entities(routed.normalized_goal) \
            if source == "chat" else None
        if entities is not None and (
                entities.schedule_kind or entities.queue_requested):
            scheduled = self._schedule_from_entities(
                routed, entities, task_id, source)
            if scheduled is not None:
                return scheduled
        if routed.action == "report":
            return self._report_reply(routed, task_id, source)
        if routed.action != "blocked_write" and any(
                w in routed.normalized_goal for w in _KNOWLEDGE_WORDS):
            return self._knowledge_reply(routed, task_id, source)
        if routed.action != "execute":
            status = "blocked_write" if routed.action == "blocked_write" \
                else "planned_not_executable"
            self.tasks.record(
                task_id=task_id, source=source, goal=routed.goal,
                routed_agent=routed.routed_agent,
                executor_agent=None, tool_id=None, status=status,
                verdict=None, summary=routed.reason)
            return ChatReply(
                task_id, routed.action, status, routed.routed_agent,
                None, None, routed.reason, "", None)
        if entities is not None and entities.quantity is not None \
                and "任务" in entities.cleaned_text \
                and routed.action == "execute":
            limit = min(entities.quantity, 100)
            rows = self.tasks.recent(limit)
            output = "\n".join(
                f"- [{t['created_at'][:19]}] {t['goal'][:60]} "
                f"→ {t['status']}" for t in rows) or "暂无任务历史。"
            summary = f"最近 {limit} 条任务（数量实体解析）。"
            self.tasks.record(
                task_id=task_id, source=source, goal=routed.goal,
                routed_agent="commander", executor_agent=None,
                tool_id=None, status="completed", verdict=None,
                summary=summary, output=output)
            return ChatReply(
                task_id, "execute", "completed", "commander", None,
                None, summary, output, None)
        if not self.session_executor_enabled:
            summary = ("engineering 执行器未启用（会话级只读执行未开启），"
                       "任务只规划不执行。")
            self.tasks.record(
                task_id=task_id, source=source, goal=routed.goal,
                routed_agent=routed.routed_agent, executor_agent=None,
                tool_id=routed.tool_id, status="planned_not_executable",
                verdict=None, summary=summary)
            return ChatReply(
                task_id, "planned_only", "planned_not_executable",
                routed.routed_agent, routed.tool_id, None, summary,
                "", None)
        self._refresh_skills()
        enabled_match = match_skill_with_hits(
            routed.normalized_goal, self.skills)
        disabled_match = match_skill_with_hits(
            routed.normalized_goal, self.disabled_skills)
        # 被禁 elevated 优先拦截：命中数不低于已启用技能时，
        # 不得借已启用 standard 技能绕过高风险意图拦截。
        if disabled_match is not None \
                and disabled_match[0].risk_level == "elevated" \
                and (enabled_match is None
                     or disabled_match[1] >= enabled_match[1]):
            disabled = disabled_match[0]
        elif enabled_match is not None:
            return self._run_skill(
                enabled_match[0], routed, task_id, source)
        else:
            disabled = disabled_match[0] if disabled_match else None
        if disabled is not None:
            reason = ("高风险技能默认禁用" if not disabled.default_enabled
                      else "未启用")
            summary = (f"匹配技能「{disabled.title}」({disabled.name}) "
                       f"{reason}，不执行。显式启用："
                       f"py tools\\skills.py enable {disabled.name}")
            self.tasks.record(
                task_id=task_id, source=source, goal=routed.goal,
                routed_agent=routed.routed_agent, executor_agent=None,
                tool_id=f"skill:{disabled.name}",
                status="blocked_not_enabled", verdict=None,
                summary=summary)
            return ChatReply(
                task_id, "skill", "blocked_not_enabled",
                routed.routed_agent, f"skill:{disabled.name}", None,
                summary, "", None)
        result = self.composite.run_composite(
            task_id=task_id, goal=routed.goal,
            tool_id=routed.tool_id or "", arguments=routed.arguments,
            executor_agent=routed.executor_agent, tags=["chat"])
        summary = f"{routed.reason}。{result.summary}"
        if routed.tool_id == "web.fetch" and result.status == "completed":
            summary += self._ingest_fetch_output(result.output)
        # 本地模型总结：仅显式启用时调用；失败自动降级 Mock 并
        # 如实标注来源。总结只是标注，不改状态/审计结论。
        model_source = "mock_fallback"
        model_label = "Mock 规则理解（本轮未调用模型）"
        if self.enable_local_model \
                and result.status == "completed" \
                and result.output.strip():
            try:
                assisted = self.assistant.summarize(
                    result.output[:MAX_SUMMARIZE_INPUT_CHARS],
                    goal=routed.goal)
            except ValueError:
                assisted = None
            if assisted is not None:
                summary += (f"\n[模型总结] {assisted.text}")
                model_source = assisted.source
                model_label = assisted.source_label
        self.tasks.record(
            task_id=task_id, source=source, goal=routed.goal,
            routed_agent=routed.routed_agent,
            executor_agent=routed.executor_agent,
            tool_id=routed.tool_id, status=result.status,
            verdict=result.verdict, summary=summary,
            output=result.output, audit_id=result.audit_id)
        if result.status != "completed":
            try:
                AlertStore(self.data_dir / "agent_state.sqlite3") \
                    .raise_alert(
                        source="chat", category="task_failed",
                        severity="warning",
                        message=f"任务失败 {task_id}：{summary[:300]}",
                        dedupe_key=f"task:{task_id}")
            except Exception:
                pass
        return ChatReply(
            task_id, "execute", result.status, routed.routed_agent,
            routed.tool_id, result.verdict, summary, result.output,
            result.audit_id,
            recalled_memories=len(result.recalled_memory_ids),
            model_source=model_source, model_label=model_label)


    def _schedule_from_entities(self, routed, entities, task_id,
                                source) -> ChatReply | None:
        """时间/排队实体接入队列与调度器；不构成授权。

        - 一次性未来时刻/显式排队 → 任务队列（available_at 延迟
          可用 + 优先级），到点由 tick 消费，执行仍走既有安全门。
        - 每日/间隔周期 → 调度器只读巡检（工具须在只读白名单，
          技能/报告等复合动作不支持周期化，明确拒绝不立即执行）。
        - 写意图/未启用领域/问候不排期，返回 None 走原拦截路径。
        """
        if routed.action not in ("execute", "report"):
            return None
        cleaned = entities.cleaned_text.strip()
        if not cleaned:
            return ChatReply(
                task_id, "clarify", "needs_clarification",
                "commander", None, None,
                "时间/优先级我记下了，但要做什么任务？"
                "比如「明天9点查看项目结构」。", "", None,
                clarification="要做什么任务？")
        notes = "；".join(routed.nlu_notes)
        prefix = f"（{notes}）" if notes else ""
        if entities.schedule_kind in ("daily", "interval"):
            self._refresh_skills()
            skill = match_skill(cleaned, self.all_skills)
            if routed.action != "execute" or skill is not None \
                    or routed.tool_id not in READONLY_TOOL_IDS:
                summary = (
                    f"{prefix}周期定时只支持单个只读工具巡检"
                    "（如「每天9点查看项目结构」）；技能/报告等"
                    "复合动作请用一次性排队或自动化规则，"
                    "本次未执行、未排期。")
                self.tasks.record(
                    task_id=task_id, source=source, goal=routed.goal,
                    routed_agent=routed.routed_agent,
                    executor_agent=None, tool_id=routed.tool_id,
                    status="planned_not_executable", verdict=None,
                    summary=summary)
                return ChatReply(
                    task_id, "schedule", "planned_not_executable",
                    routed.routed_agent, routed.tool_id, None,
                    summary, "", None)
            try:
                job = self.scheduler.add_job(
                    name=cleaned[:60], goal=cleaned,
                    tool_id=routed.tool_id or "",
                    arguments=dict(routed.arguments),
                    daily_time=entities.daily_time
                    if entities.schedule_kind == "daily" else None,
                    interval_seconds=entities.interval_seconds
                    if entities.schedule_kind == "interval" else None)
            except ValueError as exc:
                summary = f"定时任务被拒绝：{exc}。本次未执行。"
                return ChatReply(
                    task_id, "schedule", "failed",
                    routed.routed_agent, routed.tool_id, None,
                    summary, "", None)
            summary = (
                f"{prefix}已创建定时巡检 {job.job_id}「{cleaned}」"
                f"（{entities.describe()}，下次 {job.next_run_at}）。"
                "调度 tick 推进时执行，仍走 ticket/审计安全门；"
                "/schedule 查看。")
            self.tasks.record(
                task_id=task_id, source=source, goal=routed.goal,
                routed_agent=routed.routed_agent, executor_agent=None,
                tool_id=routed.tool_id, status="scheduled",
                verdict=None, summary=summary)
            return ChatReply(
                task_id, "schedule", "scheduled",
                routed.routed_agent, routed.tool_id, None, summary,
                "", None)
        # 一次性未来 / 显式排队 → 队列（延迟可用 + 优先级）。
        try:
            task = self.queue.submit(
                cleaned, priority=entities.priority, source="chat",
                available_at=entities.scheduled_at)
        except ValueError as exc:
            return ChatReply(
                task_id, "queue", "failed", routed.routed_agent,
                routed.tool_id, None,
                f"入队被拒绝：{exc}。本次未执行。", "", None)
        when = (f"，{entities.scheduled_at.strftime('%Y-%m-%d %H:%M')}"
                " 后可执行" if entities.scheduled_at else "")
        summary = (
            f"{prefix}已入队 {task.queue_id}「{cleaned}」"
            f"（优先级 {entities.priority_label or '普通'}"
            f"({entities.priority}){when}）。"
            "到点后 /queue tick 或调度 tick 消费，"
            "执行仍走写意图拦截/ticket/审计安全门。")
        self.tasks.record(
            task_id=task_id, source=source, goal=routed.goal,
            routed_agent=routed.routed_agent, executor_agent=None,
            tool_id=routed.tool_id, status="queued", verdict=None,
            summary=summary)
        return ChatReply(
            task_id, "queue", "queued", routed.routed_agent,
            routed.tool_id, None, summary, "", None)

    def _report_reply(self, routed, task_id, source) -> ChatReply:
        from .document_tools import submit_report
        try:
            result = submit_report(
                root=self.root, data_dir=self.data_dir)
        except Exception as exc:  # 审批门拒绝/配置损坏 fail-closed
            summary = (f"报告生成被拒绝（{type(exc).__name__}），"
                       "未写入任何文件。")
            self.tasks.record(
                task_id=task_id, source=source, goal=routed.goal,
                routed_agent="commander", executor_agent=None,
                tool_id="report.generate", status="failed",
                verdict=None, summary=summary)
            return ChatReply(
                task_id, "report", "failed", "commander",
                "report.generate", None, summary, "", None)
        if result["executed"]:
            summary = (f"报告已生成并经审批门写入 {result['path']}"
                       f"（{result['bytes']} 字节，"
                       f"decided_by={result['decided_by']}）。")
            status = "completed"
        else:
            summary = (f"报告已提交写审批队列（{result['status']}），"
                       "超出始终允许范围，需人工批准："
                       "py tools\\approvals.py list")
            status = "pending_approval"
        self.tasks.record(
            task_id=task_id, source=source, goal=routed.goal,
            routed_agent="commander", executor_agent="engineering",
            tool_id="report.generate", status=status, verdict=None,
            summary=summary, output=json.dumps(result, ensure_ascii=False))
        return ChatReply(
            task_id, "report", status, "commander", "report.generate",
            None, summary, json.dumps(result, ensure_ascii=False), None)

    def _ingest_fetch_output(self, output: str) -> str:
        """抓取成功则沉淀知识库；not_enabled/解析失败不入库。"""
        try:
            payload = json.loads(output)
        except (TypeError, ValueError):
            return ""
        if not isinstance(payload, dict) \
                or payload.get("status") != "fetched" \
                or not payload.get("text"):
            return "（transport 未开启，未抓取、未入库）" \
                if isinstance(payload, dict) and \
                payload.get("status") == "not_enabled" else ""
        doc_id = self.knowledge.add(
            title=payload.get("title", ""),
            source=payload.get("final_url") or payload.get("url", ""),
            content=payload["text"], source_type="web",
            summary=payload.get("summary", ""),
            fetched_at=payload.get("fetched_at"))
        return f"已沉淀知识库（doc {doc_id}，来源标注保留）。"

    def _knowledge_reply(self, routed, task_id, source) -> ChatReply:
        query = routed.normalized_goal or routed.goal
        for word in _KNOWLEDGE_WORDS:
            query = query.replace(word, " ")
        query = query.strip(" ：:？?。") or routed.goal
        # 语义混合召回：知识库 + 长期记忆，统一排序带引用。
        hits = hybrid_search(
            query, knowledge_base=self.knowledge,
            memory_store=self.memory, limit=5)
        if hits:
            lines = [f"语义检索「{query}」命中 {len(hits)} 条"
                     "（知识库+长期记忆）："]
            for index, hit in enumerate(hits, 1):
                tag_text = (f" 标签：{'/'.join(hit.tags[:5])}"
                            if hit.tags else "")
                lines.append(
                    f"{hit.citation(index)}"
                    f"（相似度 {hit.score:.2f}）{tag_text}\n"
                    f"  {hit.snippet[:300]}")
            output = "\n".join(lines)
            summary = ("已根据本地知识库与长期记忆语义召回回答"
                       "并标注来源（未联网）。")
            status = "completed"
        else:
            output = ""
            summary = ("知识库暂无相关内容。可先用 tools/knowledge.py "
                       "add-file 入库文档，或显式开启 web.fetch 抓取"
                       "allowlist 网页后自动沉淀。")
            status = "completed"
        self.tasks.record(
            task_id=task_id, source=source, goal=routed.goal,
            routed_agent="commander", executor_agent=None,
            tool_id="knowledge.search", status=status, verdict=None,
            summary=summary, output=output)
        return ChatReply(
            task_id, "knowledge", status, "commander",
            "knowledge.search", None, summary, output, None)

    def _run_skill(self, skill, routed, task_id, source) -> ChatReply:
        params = {}
        path = _extract_path(routed.normalized_goal or routed.goal)
        if path and "path" in skill.parameters:
            params["path"] = path
        run = self.skill_runner.run(
            skill, task_id=task_id, goal=routed.goal, params=params)
        summary = f"匹配技能「{skill.title}」。{run.summary}"
        self.tasks.record(
            task_id=task_id, source=source, goal=routed.goal,
            routed_agent=routed.routed_agent,
            executor_agent="engineering",
            tool_id=f"skill:{skill.name}", status=run.status,
            verdict=run.verdict, summary=summary, output=run.output,
            audit_id=run.audit_ids[-1] if run.audit_ids else None)
        return ChatReply(
            task_id, "skill", run.status, routed.routed_agent,
            f"skill:{skill.name}", run.verdict, summary, run.output,
            run.audit_ids[-1] if run.audit_ids else None,
            recalled_memories=run.recalled_memories,
            skill_steps=run.steps_executed)

    # ------------------------------------------------------ 定时巡检
    def run_scheduled_job(self, job: ScheduledJob) -> dict:
        """调度器 runner：只读巡检走复合服务，失败留协调审计。"""
        task_id = f"sched-{job.job_id}-{uuid.uuid4().hex[:8]}"
        result = self.composite.run_composite(
            task_id=task_id, goal=job.goal, tool_id=job.tool_id,
            arguments=dict(job.arguments),
            executor_agent="engineering", tags=["scheduled", job.job_id])
        self.tasks.record(
            task_id=task_id, source=f"schedule:{job.job_id}",
            goal=job.goal, routed_agent="commander",
            executor_agent="engineering", tool_id=job.tool_id,
            status=result.status, verdict=result.verdict,
            summary=result.summary, output=result.output,
            audit_id=result.audit_id)
        if result.status != "completed":
            self.coord_audit.record(
                "scheduled_task_alert", from_role="general_manager",
                to_role="auditor", envelope_id=task_id,
                detail=f"job={job.job_id} status={result.status} "
                       f"{result.summary[:300]}")
        return {"status": result.status, "summary": result.summary,
                "audit_id": result.audit_id, "verdict": result.verdict}

    def tick_scheduler(self, *, now: datetime | None = None) -> list:
        return self.scheduler.tick(self.run_scheduled_job, now=now)

    # ------------------------------------------------------ 任务队列
    def run_queued_task(self, task: QueuedTask) -> dict:
        """队列 runner：走对话执行层既有安全门（写意图拦截、
        ticket/审计/审批门不变），队列本身不构成授权。"""
        reply = self.handle_text(task.payload, source="queue")
        return {"status": reply.status, "summary": reply.summary,
                "output": reply.output, "audit_id": reply.audit_id,
                "verdict": reply.verdict}

    def tick_queue(self, *, worker_id: str = "chat-worker",
                   now: datetime | None = None):
        """单步消费一个队列任务（不常驻），空队列返回 None。"""
        return self.queue.tick(self.run_queued_task,
                               worker_id=worker_id, now=now)

    def tick_rules(self, *, now: datetime | None = None) -> list:
        """单步评估自动化规则（默认无规则零执行；动作白名单、
        冷却+每日上限防风暴，不绕审批门/能力边界）。"""
        return self.rules.tick(now=now)

    def tick_all(self, *, now: datetime | None = None) -> dict:
        """调度整合单步：自动化规则评估 + 到期定时任务 +
        一个队列任务（规则入队的任务本格即可被消费）。"""
        return {"rules": self.tick_rules(now=now),
                "scheduled": self.tick_scheduler(now=now),
                "queue": self.tick_queue(now=now)}

    # ------------------------------------------------------ 命令
    def handle_command(self, text: str) -> str | None:
        """处理 /命令；非命令返回 None。"""
        stripped = (text or "").strip()
        if not stripped.startswith("/"):
            return None
        parts = stripped[1:].split(maxsplit=1)
        command = parts[0].casefold() if parts else ""
        argument = parts[1].strip() if len(parts) > 1 else ""
        if command in ("help", "h", "?"):
            return (
                "命令：/status 平台与角色状态 · /skills 技能列表 · "
                "/plugins 插件列表 · "
                "/knowledge [关键词] 知识库检索 · /memory [关键词] 记忆 · "
                "/approvals 待审批写请求（只读查看，决定用 "
                "tools/approvals.py）· /tasks 最近任务 · "
                "/schedule 定时任务 · /queue 任务队列 · /evaluate 能力评估 · "
                "/reviews 最近复盘 · /health 健康检查 · "
                "/alerts [ack <id>] 告警中心 · /backup [create] 数据备份 · "
                "/rules [tick|enable <id>|disable <id>] 自动化规则 · "
                "/collab <任务> 协作流水线（研究→执行→审计）· "
                "/roles 智能体团队与专长 · "
                "/model 当前模型来源 · /ask <问题> 本地模型对话"
                "（默认 Mock 降级）· /review <文本> 本地模型审查建议 · "
                "/context 对话上下文 · /new 新会话（清空上下文）· "
                "/exit 退出\n"
                "自然语言示例：查看项目结构 / 读取 README.md / "
                "搜索包含 Guardian 的文件 / 查看 git 状态 / 系统信息 / "
                "做一次项目巡检")
        if command == "model":
            return self._model_text()
        if command == "ask":
            return self._ask_text(argument)
        if command == "review":
            return self._review_text(argument)
        if command == "collab":
            return self._collab_text(argument)
        if command == "roles":
            return self._roles_text()
        if command == "skills":
            return self._skills_text()
        if command == "plugins":
            return self._plugins_text()
        if command == "knowledge":
            return self._knowledge_text(argument)
        if command == "status":
            return self._status_text()
        if command == "memory":
            return self._memory_text(argument)
        if command == "approvals":
            return self._approvals_text()
        if command == "tasks":
            return self._tasks_text()
        if command == "schedule":
            return self._schedule_text()
        if command == "queue":
            return self._queue_text(argument)
        if command == "evaluate":
            return format_evaluation(collect_evaluation(self.data_dir))
        if command == "reviews":
            return self._reviews_text()
        if command == "health":
            return format_health(collect_health(
                self.root, self.data_dir, raise_alerts=True))
        if command == "alerts":
            return self._alerts_text(argument)
        if command == "backup":
            return self._backup_text(argument)
        if command == "rules":
            return self._rules_text(argument)
        if command == "context":
            return self._context_text()
        if command == "new":
            self.conversation_store.reset(self.context.session_id)
            from .conversation import ConversationContext
            self.context = ConversationContext(
                session_id=self.context.session_id)
            return "已开启新会话，上下文已清空（任务历史与记忆保留）。"
        if command in ("exit", "quit"):
            return "__EXIT__"
        return f"未知命令 /{command}，用 /help 查看。"

    def _model_text(self) -> str:
        status = self.assistant.status()
        lines = [f"当前模型来源：{status['source_label']}",
                 f"传输启用={status['transport_enabled']}"
                 "（默认禁用，连回环也不连；显式 --enable-local "
                 "才连本机 127.0.0.1:11434）"]
        if status["identity_warning"]:
            lines.append(f"⚠ {status['identity_warning']}")
        lines.append("模型输出仅为建议，永不构成授权；"
                     "执行与审计结论由平台固定。")
        return "\n".join(lines)

    def _ask_text(self, argument: str) -> str:
        question = argument.strip()
        if not question:
            return ("用法：/ask <问题>（本地模型对话，只回文本"
                    "建议不执行；默认 Mock 降级，--enable-local "
                    "才用本机 Ollama）")
        try:
            reply = self.assistant.chat(question)
        except ValueError as exc:
            return f"对话输入被拒绝：{exc}"
        return f"[模型] {reply.source_label}\n{reply.text}"

    def _review_text(self, argument: str) -> str:
        text = argument.strip()
        if not text:
            return ("用法：/review <文本>（本地模型审查建议，"
                    "结构化校验后仅作建议，不覆盖平台审计结论；"
                    "默认 Mock 降级）")
        try:
            reply = self.assistant.review(text)
        except ValueError as exc:
            return f"审查输入被拒绝：{exc}"
        return f"[模型] {reply.source_label}\n{reply.text}"

    def _collab_text(self, argument: str) -> str:
        goal = argument.strip()
        if not goal:
            return ("用法：/collab <任务>（按领域派给专长角色，"
                    "研究→执行→审计三段；未启用角色只规划不执行）")
        routed = route_task(goal)
        tool_id = routed.tool_id or "project.list_directory"
        arguments = routed.arguments if routed.tool_id else {"path": ""}
        if routed.action == "blocked_write":
            return ("写意图不在协作流水线自动执行：须提交写请求并经"
                    "人工审批（tools/approvals.py），未批准一律不写。")
        try:
            result = self.collaboration.run(
                task_id=f"collab-{uuid.uuid4().hex[:12]}",
                goal=goal, domain=routed.domain,
                tool_id=tool_id, arguments=arguments)
        except (CollaborationError, ValueError) as exc:
            return f"协作流水线被拒绝：{exc}"
        self.tasks.record(
            task_id=result.task_id, source="collaboration",
            goal=goal, routed_agent=result.assignment.agent_id,
            executor_agent=result.assignment.agent_id
            if result.status == "completed" else None,
            tool_id=tool_id, status=result.status,
            verdict=result.verdict, summary=result.summary,
            output=result.output, audit_id=result.audit_id)
        return result.render()

    def _roles_text(self) -> str:
        counts = self.memory.namespace_counts()
        lines = ["智能体团队（专长路由 · 角色记忆隔离）："]
        for row in self.collaboration.router.roster():
            state = "已启用" if row["enabled"] else "未启用（只规划）"
            lines.append(
                f"- {row['agent_name']}({row['agent_id']}) "
                f"领域 {row['domain']} · {state} · 研究能力 "
                f"{row['research_capability']} · 记忆区 "
                f"{row['memory_namespace']}"
                f"（{counts.get(row['memory_namespace'], 0)} 条）")
        lines.append(
            f"共享记忆区 shared（{counts.get('shared', 0)} 条）："
            "全员可召回；各角色私有记忆互不串入。")
        lines.append("用 /collab <任务> 走研究→执行→审计流水线。")
        return "\n".join(lines)

    def _context_text(self) -> str:
        ctx = self.context
        lines = [f"对话上下文（会话 {ctx.session_id}，"
                 f"已 {ctx.turn_count} 轮，跨进程恢复）："]
        lines.append(f"- 上一个文件：{ctx.last_path or '无'}")
        lines.append(f"- 上一个目录：{ctx.last_dir or '无'}")
        lines.append(f"- 上一个关键词：{ctx.last_query or '无'}")
        lines.append(f"- 上一个任务：{ctx.last_goal or '无'}"
                     + (f"（{ctx.last_status}）"
                        if ctx.last_status else ""))
        if ctx.pending_clarification:
            lines.append("- 待澄清："
                         + ctx.pending_clarification.get(
                             "question", ""))
        lines.append("可说「读取刚才那个文件」「上一个任务结果怎么样」"
                     "「再来一次」；/new 清空上下文。")
        return "\n".join(lines)

    def _backup_text(self, argument: str) -> str:
        if argument.strip().casefold() == "create":
            result = create_backup(self.root)
            manifest = result["manifest"]
            return (f"备份完成：{result['name']}（文件 "
                    f"{manifest['file_count']} 个 / "
                    f"{manifest['total_bytes']} 字节，密钥未入包，"
                    f"轮转保留最近 {result['keep']} 份）。")
        data = collect_backups(self.data_dir)
        if not data.get("backups"):
            return ("尚无数据备份。用 /backup create 一键备份"
                    "（data 关键库+config+skills，排除密钥），"
                    "恢复演练用 py tools\\backup.py drill <zip>。")
        lines = [f"数据备份共 {data['total']} 份"
                 "（/backup create 新增，演练/恢复用 tools/backup.py）："]
        lines += [f"- {b['name']}（{b['size_bytes']} 字节，"
                  f"{b['modified']}）" for b in data["backups"][:10]]
        return "\n".join(lines)

    def _rules_text(self, argument: str) -> str:
        parts = argument.split(maxsplit=1)
        try:
            if parts and parts[0] == "tick":
                results = self.tick_rules()
                if not results:
                    return "规则 tick：无规则触发。"
                return "\n".join(
                    f"- [{r['status']}] {r['name']} "
                    f"{r['event_type']} → {r['action_type']}："
                    f"{r.get('outcome') or r['detail']}"
                    for r in results)
            if parts and parts[0] in ("enable", "disable") \
                    and len(parts) == 2:
                rule = self.rules.set_enabled(
                    parts[1].strip(), parts[0] == "enable")
                return (f"规则 {rule.name}({rule.rule_id}) 已"
                        f"{'启用' if rule.enabled else '禁用'}。")
        except RuleError as exc:
            return f"规则操作被拒绝：{exc}"
        return format_rules(collect_rules(self.data_dir))

    def _alerts_text(self, argument: str) -> str:
        store = AlertStore(self.data_dir / "agent_state.sqlite3")
        parts = argument.split(maxsplit=1)
        if parts and parts[0] == "ack" and len(parts) == 2:
            ok = store.acknowledge(parts[1].strip())
            return (f"告警 {parts[1].strip()} 已确认。" if ok
                    else "未找到该未确认告警（可能已确认）。")
        data = collect_alerts(self.data_dir)
        if data.get("state") == "unavailable":
            return "告警中心：数据不可读（unavailable），不编造数字。"
        if not data["alerts"]:
            return "告警中心：暂无告警。✅"
        lines = [f"告警中心：未确认 {data['unacknowledged']} 条"
                 f"（critical {data['critical_unacknowledged']}），"
                 "确认用 /alerts ack <alert_id>"]
        for alert in data["alerts"][:10]:
            state = "已确认" if alert.get("acknowledged") else "未确认"
            lines.append(
                f"- [{alert.get('severity')}/{state}] "
                f"{alert.get('alert_id')} ({alert.get('source')}/"
                f"{alert.get('category')}) x{alert.get('occurrences', 1)} "
                f"{str(alert.get('message') or '')[:160]}")
        return "\n".join(lines)

    def _reviews_text(self) -> str:
        records = self.improvement.store.recent(10)
        if not records:
            return "暂无复盘记录（复合任务/目标/技能完成后自动生成）。"
        lines = [f"最近复盘 {len(records)} 条："]
        for record in records:
            lines.append(
                f"- [{record.kind}/{record.category}] "
                f"{record.status} {record.summary[:120]}")
            if record.suggestions:
                lines.append(
                    f"  改进建议：{record.suggestions[0]}")
        return "\n".join(lines)

    def _knowledge_text(self, query: str) -> str:
        if not query:
            recent = self.knowledge.recent(5)
            head = (f"知识库共 {self.knowledge.count()} 条"
                    f"（FTS5 {'可用' if self.knowledge.fts_available else '不可用，LIKE 降级'}），最近：")
            if not recent:
                return head + "\n（暂无，用 tools/knowledge.py 入库）"
            return head + "\n" + "\n".join(
                f"- {r['title'] or '（无标题）'} — {r['source']} "
                f"[{r['source_type']}] {r['fetched_at'][:19]}"
                for r in recent)
        hits = hybrid_search(
            query, knowledge_base=self.knowledge,
            memory_store=self.memory, limit=5)
        if not hits:
            return f"语义检索「{query}」无命中。"
        return (f"语义检索「{query}」命中 {len(hits)} 条"
                "（知识库+长期记忆）：\n" + "\n".join(
                    f"{hit.citation(i)}（相似度 {hit.score:.2f}）\n"
                    f"  {hit.snippet[:300]}"
                    for i, hit in enumerate(hits, 1)))

    def _skills_text(self) -> str:
        self._refresh_skills()
        if not self.all_skills:
            return "暂无可用技能（skills/ 目录为空或校验未通过）。"
        lines = [f"技能 {len(self.all_skills)} 个"
                 f"（已启用 {len(self.skills)}，说触发词即可执行；"
                 "目录/安装/启用管理用 tools/skills.py "
                 "catalog|search|install-local|enable）："]
        for skill in sorted(self.all_skills.values(),
                            key=lambda item: item.name):
            mark = "已启用" if skill.name in self.skills else "未启用"
            risk = "高风险" if skill.risk_level == "elevated" else "标准"
            lines.append(
                f"- {skill.title}({skill.name})[{skill.category} "
                f"v{skill.version} 评分{skill.rating:.1f} {risk} {mark}]："
                f"{skill.description} 触发：{'/'.join(skill.triggers)}")
        return "\n".join(lines)

    def _plugins_text(self) -> str:
        data = collect_plugins(
            self.root / "plugins", data_dir=self.data_dir)
        if data.get("error"):
            return (f"插件清单/状态校验失败（{data['error']}），"
                    "全部插件未启用。用 tools/plugins.py list 查看详情。")
        rows = data.get("plugins") or []
        if not rows:
            return "暂无插件（plugins/ 目录为空）。"
        lines = [f"插件 {len(rows)} 个（启用 {data['enabled_count']}，"
                 "默认禁用，管理用 tools/plugins.py "
                 "enable|disable <名称>）："]
        for row in rows:
            tools = "/".join(t["tool_id"] for t in row["tools"])
            deps = "/".join(d["name"] for d in row.get("dependencies")
                            or []) or "无"
            usage = row.get("usage_today") or {}
            lines.append(
                f"- {row['title']}({row['name']} v{row['version']})"
                f"[{row.get('category', '通用')} "
                f"评分{row.get('rating', 0):.1f} "
                f"{'已启用' if row['enabled'] else '已禁用'}]："
                f"{row['description']} 工具：{tools}；依赖：{deps}；"
                f"今日调用 {usage.get('calls', 0)} 次")
        return "\n".join(lines)

    def _status_text(self) -> str:
        lines = ["轩哥AI智能体平台 · 本地对话入口状态"]
        for agent_id in ("commander", "engineering", "safety_supervisor"):
            config = self.config_agents.get(agent_id)
            if config is None:
                continue
            state = "已启用" if config.enabled else "配置未启用"
            if agent_id == "engineering" \
                    and self.session_executor_enabled:
                state += " · 本会话只读执行已启用（仅 project.read）"
            lines.append(f"- {config.name}({agent_id})：{state}，"
                         f"权限 {', '.join(config.permissions)}")
        others = [a for a in self.config_agents.values()
                  if a.id not in ("commander", "engineering",
                                  "safety_supervisor")]
        lines.append("- 其他专业智能体：" + "、".join(
            f"{a.name}({'启用' if a.enabled else '未启用'})"
            for a in others))
        approvals = pending_approvals(self.data_dir)
        lines.append(f"记忆 {self.memory.count()} 条 · "
                     f"知识库 {self.knowledge.count()} 条 · "
                     f"任务历史 {self.tasks.count()} 条 · "
                     "待审批写请求 "
                     + (f"{approvals['pending']} 条"
                        if approvals["pending"] is not None
                        else "数据不可读") + "")
        jobs = self.scheduler.list_jobs()
        enabled = [j for j in jobs if j.enabled]
        lines.append(f"定时任务 {len(jobs)} 个（启用 {len(enabled)}）"
                     + (f"，下次 {min(j.next_run_at for j in enabled)}"
                        if enabled else ""))
        lines.append("安全门：写操作需人工审批 · OKX/模拟交易未开启 · "
                     f"web.fetch {'已开启' if self.enable_web_fetch else '未开启'} · "
                     f"代码沙箱 {'已开启' if self.enable_code_sandbox else '未开启'} · "
                     f"插件启用 {len(self.enabled_plugin_list)} 个 · "
                     "生产 Listener/SCM 未启动 · Mock 规划器零成本")
        lines.append("模型来源：" + self.assistant.status()
                     ["source_label"])
        return "\n".join(lines)

    def _memory_text(self, query: str) -> str:
        if query:
            records = self.memory.recall(query, limit=10)
            head = f"记忆召回「{query}」{len(records)} 条："
        else:
            records = self.memory.recent(10)
            head = f"长期记忆共 {self.memory.count()} 条，最近 {len(records)} 条："
        if not records:
            return head + "\n（暂无）"
        return head + "\n" + "\n".join(
            f"- [{r.created_at[:19]}][{r.namespace}] "
            f"{r.content[:160]}"
            f"（标签 {', '.join(r.tags) or '无'}）" for r in records)

    def _approvals_text(self) -> str:
        approvals = pending_approvals(self.data_dir)
        if not approvals["queue_exists"]:
            return "审批队列尚不存在，待审批写请求 0 条。"
        if approvals.get("error"):
            return f"审批队列读取失败（{approvals['error']}）。"
        if not approvals["requests"]:
            return "待审批写请求 0 条。"
        lines = [f"待审批写请求 {approvals['pending']} 条"
                 + ("（仅显示最近 20 条）"
                    if approvals.get("truncated") else "")
                 + "（决定请用 tools/approvals.py）："]
        lines += [
            f"- {r['request_id']} {r['agent_id']} -> {r['path']} "
            f"过期 {r['expires_at']} {r['summary']}"
            for r in approvals["requests"]]
        return "\n".join(lines)

    def _tasks_text(self) -> str:
        tasks = self.tasks.recent(10)
        if not tasks:
            return "暂无任务历史。"
        return "最近任务：\n" + "\n".join(
            f"- [{t['created_at'][:19]}] ({t['source']}) {t['goal'][:60]} "
            f"→ {t['status']}"
            + (f" / 审计 {t['verdict']}" if t["verdict"] else "")
            for t in tasks)

    def _queue_text(self, argument: str) -> str:
        """ /queue [submit <任务>|tick|cancel <id>|status <id>] """
        parts = argument.strip().split(maxsplit=1)
        action = parts[0].casefold() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        try:
            if action == "submit":
                if not rest:
                    return "用法：/queue submit <任务>（入队待执行）"
                entities = extract_entities(
                    normalize_text(rest)[0])
                payload = entities.cleaned_text.strip() or rest
                task = self.queue.submit(
                    payload, source="chat",
                    priority=entities.priority,
                    available_at=entities.scheduled_at)
                when = (f"，{task.available_at} 后可执行"
                        if task.available_at else "")
                return (f"已入队 {task.queue_id}「{task.title}」"
                        f"（优先级 {task.priority}{when}，queued）。"
                        "用 /queue tick 单步执行，或挂调度 tick。")
            if action == "tick":
                outcome = self.tick_queue()
                if outcome is None:
                    return "队列为空，本格无任务可执行。"
                line = (f"队列任务 {outcome.queue_id}"
                        f"「{outcome.title}」→ {outcome.status}"
                        + (f" / 审计 {outcome.verdict}"
                           if outcome.verdict else "")
                        + f"：{outcome.summary[:300]}")
                if outcome.alert_created:
                    line += "\n⚠ 已生成失败告警（/alerts 查看）。"
                return line
            if action == "cancel":
                task = self.queue.cancel(rest)
                return f"已取消 {task.queue_id}「{task.title}」（未执行）。"
            if action == "status":
                task = self.queue.get(rest)
                if task is None:
                    return f"未找到队列任务 {rest}。"
                return (f"{task.queue_id}「{task.title}」"
                        f"状态 {task.status} · 优先级 {task.priority}"
                        f" · 来源 {task.source} · 入队 {task.created_at}"
                        + (f" · 结果 {task.result_status}"
                           if task.result_status else "")
                        + (f"\n{task.summary[:500]}"
                           if task.summary else ""))
            if action:
                return ("用法：/queue 查看队列 · /queue submit <任务> · "
                        "/queue tick 执行一个 · /queue cancel <id> · "
                        "/queue status <id>")
        except ValueError as exc:
            return f"拒绝：{exc}"
        counts = self.queue.counts()
        tasks = self.queue.list_tasks(limit=10)
        if not tasks:
            return ("任务队列为空。用 /queue submit <任务> 入队，"
                    "/queue tick 单步执行（不常驻）。")
        lines = [f"任务队列：queued {counts['queued']} · "
                 f"running {counts['running']} · done {counts['done']} · "
                 f"failed {counts['failed']} · "
                 f"cancelled {counts['cancelled']}"]
        lines += [
            f"- {t.queue_id} [{t.status}] 优先级 {t.priority} "
            f"「{t.title}」"
            + (f" → {t.result_status}" if t.result_status else "")
            for t in tasks]
        return "\n".join(lines)

    def _schedule_text(self) -> str:
        jobs = self.scheduler.list_jobs()
        if not jobs:
            return ("暂无定时任务。用 tools/agent_scheduler.py add "
                    "添加只读巡检，tick --once 推进一格。")
        lines = ["定时任务："]
        for job in jobs:
            schedule = f"每 {job.interval_seconds}s" \
                if job.schedule_type == "interval" \
                else f"每日 {job.daily_time}"
            lines.append(
                f"- {job.job_id}「{job.name}」{schedule} · "
                f"{'启用' if job.enabled else '停用'} · "
                f"下次 {job.next_run_at} · 上次 {job.last_status or '未运行'}")
        alerts = self.scheduler.alerts(unacknowledged_only=True)
        if alerts:
            lines.append(f"未确认告警 {len(alerts)} 条，最近："
                         f"{alerts[0]['message'][:160]}")
        return "\n".join(lines)


def build_chat_service(*, root: Path | None = None,
                       data_dir: Path | None = None,
                       registry_path: Path | None = None,
                       enable_session_executor: bool = True,
                       enable_web_fetch: bool = False,
                       enable_code_sandbox: bool = False,
                       enable_local_model: bool = False,
                       local_model: str = "llama3.1",
                       local_model_transport=None,
                       session_id: str = "default"
                       ) -> AgentChatService:
    root = Path(root) if root else ROOT
    return AgentChatService(
        root=root,
        data_dir=Path(data_dir) if data_dir else root / "data",
        registry_path=Path(registry_path) if registry_path
        else root / "config" / "agents.json",
        enable_session_executor=enable_session_executor,
        enable_web_fetch=enable_web_fetch,
        enable_code_sandbox=enable_code_sandbox,
        enable_local_model=enable_local_model,
        local_model=local_model,
        local_model_transport=local_model_transport,
        session_id=session_id)
