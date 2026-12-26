"""多智能体真协作：角色专长路由 + 研究→执行→审计流水线（全离线）。

在既有地基之上深化角色分工，不改变安全边界：
- 专长路由：任务按领域关键词/显式领域派给对应专业智能体
  （engineering/quant_research/global_intelligence/computer_automation/
  business_operations），能力必须在该角色注册表权限内，能力不符
  直接 blocked（绝不换角色绕过）；未启用角色只给 plan-only 规划，
  不执行任何工具；审计员（policy）永不作执行器。
- 协作流水线：研究（专长角色规划+角色记忆召回）→ 执行（只读
  闭环 ticket/审计/成本门不变）→ 审计（审计员独立复核验收标记）
  三段模板，段间产出显式传递，每段有验收检查；任一段不通过
  后续段跳过、不沉淀经验。
- 角色记忆隔离：各角色独立命名空间 + 共享区，流水线召回/沉淀
  只进执行角色区（见 agent_core.AgentMemoryStore namespace）。

本模块不联网、不启动 Listener/SCM、不发真实请求；模型/规划输出
永不构成授权，写/交易能力永不因路由获得。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .agent_core import (
    ROLE_AGENTS, ROLE_AUDITOR, ROLE_GENERAL_MANAGER,
    SHARED_MEMORY_NAMESPACE, AgentMemoryStore, CompositeAgentService,
    MultiAgentCoordinator, TaskEnvelope, validate_memory_namespace,
)
from .agent_runtime import AgentRuntime
from .orchestrator import DOMAIN_AGENT

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PIPELINE_TEMPLATE = ROOT / "pipelines" / "research_execute_audit.json"
MAX_GOAL_CHARS = 4000
MAX_TEMPLATE_BYTES = 64 * 1024

# 领域 -> (专长智能体, 研究能力, 领域关键词)。研究能力必须是该
# 角色注册表权限之一；engineering 会话级覆盖后仅 project.read，
# 故其研究能力取 project.read（与只读执行同口径）。
DOMAIN_SPECIALISTS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "engineering": ("engineering", "project.read", (
        "代码", "文件", "目录", "项目", "测试", "git", "系统",
        "搜索", "查找", "读取", "查看", "巡检", "结构", "readme",
        "grep", "配置", "bug", "架构", "开发", "程序")),
    "quant": ("quant_research", "research.quant", (
        "btc", "eth", "okx", "行情", "交易", "下单", "做多",
        "做空", "回测", "k线", "k 线", "合约", "仓位", "量化",
        "策略研究")),
    "intelligence": ("global_intelligence", "research.public", (
        "新闻", "情报", "舆情", "全球动态", "宏观", "政策",
        "行业研究", "市场动态")),
    "computer": ("computer_automation", "computer.read", (
        "打开应用", "点击", "鼠标", "键盘", "桌面操作",
        "自动化操作电脑", "桌面", "本地文件整理")),
    "business": ("business_operations", "business.research", (
        "营销", "文案", "商业", "运营", "推广", "内容运营")),
    "general": ("commander", "task.summarize", ()),
}
# 平局确定性顺序：越具体的专业领域越优先，general 兜底。
_DOMAIN_ORDER = ("quant", "computer", "business", "intelligence",
                 "engineering", "general")
# 只读工具执行所需能力（与 readonly_agent_loop 口径一致）。
TOOL_EXECUTION_CAPABILITY = "project.read"


class CollaborationError(ValueError):
    """路由/流水线参数或模板不合法（fail-closed）。"""


@dataclass(frozen=True)
class SpecialistAssignment:
    goal: str
    domain: str
    agent_id: str
    agent_name: str
    capability: str
    mode: str            # execute | plan_only | blocked
    reason: str
    matched_keywords: tuple[str, ...] = ()
    score: int = 0

    @property
    def executable(self) -> bool:
        return self.mode == "execute"

    def to_dict(self) -> dict:
        return {
            "goal": self.goal, "domain": self.domain,
            "agent_id": self.agent_id, "agent_name": self.agent_name,
            "capability": self.capability, "mode": self.mode,
            "reason": self.reason,
            "matched_keywords": list(self.matched_keywords),
            "score": self.score,
        }


class SpecialistRouter:
    """按领域把任务派给专长角色；能力/启用校验与注册表一致。"""

    def __init__(self, runtime: AgentRuntime):
        self.runtime = runtime

    def route(self, goal: str, *, domain: str | None = None,
              capability: str | None = None) -> SpecialistAssignment:
        if not isinstance(goal, str) or not goal.strip():
            raise CollaborationError("goal must not be empty")
        if len(goal) > MAX_GOAL_CHARS:
            raise CollaborationError("goal exceeds size limit")
        goal = goal.strip()
        if domain is not None and (not isinstance(domain, str)
                or domain not in DOMAIN_SPECIALISTS):
            raise CollaborationError("unknown domain")
        if capability is not None and (
                not isinstance(capability, str)
                or not capability.strip() or len(capability) > 128
                or any(ord(c) < 32 for c in capability)):
            raise CollaborationError("capability must be non-empty text")
        lowered = goal.casefold()
        scored: list[tuple[int, int, str, tuple[str, ...]]] = []
        for index, name in enumerate(_DOMAIN_ORDER):
            _agent, _cap, keywords = DOMAIN_SPECIALISTS[name]
            hits = tuple(k for k in keywords if k.casefold() in lowered)
            scored.append((len(hits), -index, name, hits))
        if domain is not None:
            chosen_domain = domain
            hits = next(h for _s, _i, n, h in scored if n == domain)
            score = len(hits)
        else:
            score, _neg, chosen_domain, hits = max(scored)
            if score == 0:
                chosen_domain, hits = "general", ()
        agent_id, research_capability, _kw = \
            DOMAIN_SPECIALISTS[chosen_domain]
        # 与 orchestrator 领域映射保持一致（防两处漂移）。
        assert DOMAIN_AGENT[chosen_domain] == agent_id
        agent = self.runtime.agents.get(agent_id)
        if agent is None:
            return SpecialistAssignment(
                goal, chosen_domain, agent_id, agent_id,
                capability or research_capability, "blocked",
                f"专长智能体 {agent_id} 未注册，拒绝派单", hits, score)
        wanted = capability or research_capability
        if agent.mode == "policy":
            return SpecialistAssignment(
                goal, chosen_domain, agent_id, agent.name, wanted,
                "blocked", "审计员（policy）永不作执行器", hits, score)
        if wanted not in agent.permissions:
            return SpecialistAssignment(
                goal, chosen_domain, agent_id, agent.name, wanted,
                "blocked",
                f"能力 {wanted} 不在 {agent.name}({agent_id}) 授权范围"
                f" {list(agent.permissions)}，拒绝派单（不换角色绕过）",
                hits, score)
        if not agent.enabled:
            return SpecialistAssignment(
                goal, chosen_domain, agent_id, agent.name, wanted,
                "plan_only",
                f"已派给 {agent.name}({agent_id})，该专业智能体当前"
                "未启用，只规划不执行（启用需单独批准）",
                hits, score)
        if chosen_domain == "general":
            return SpecialistAssignment(
                goal, chosen_domain, agent_id, agent.name, wanted,
                "plan_only",
                "通用任务由总经理接单汇总，无专长执行落点，只规划",
                hits, score)
        return SpecialistAssignment(
            goal, chosen_domain, agent_id, agent.name, wanted,
            "execute",
            f"总经理派单 → {agent.name}({agent_id}) 专长执行 "
            f"（{wanted}）→ 审计员复核",
            hits, score)

    def roster(self) -> list[dict]:
        """角色名册：领域/专长/启用状态/能力/记忆命名空间。"""
        rows = []
        for domain in _DOMAIN_ORDER:
            agent_id, capability, keywords = DOMAIN_SPECIALISTS[domain]
            agent = self.runtime.agents.get(agent_id)
            rows.append({
                "domain": domain, "agent_id": agent_id,
                "agent_name": agent.name if agent else agent_id,
                "research_capability": capability,
                "enabled": bool(agent and agent.enabled),
                "mode": agent.mode if agent else "missing",
                "permissions": list(agent.permissions) if agent else [],
                "memory_namespace": agent_id,
                "keywords": list(keywords),
            })
        auditor = self.runtime.agents.get(ROLE_AGENTS[ROLE_AUDITOR])
        rows.append({
            "domain": "audit",
            "agent_id": ROLE_AGENTS[ROLE_AUDITOR],
            "agent_name": auditor.name if auditor else "审计员",
            "research_capability": "task.review",
            "enabled": bool(auditor and auditor.enabled),
            "mode": auditor.mode if auditor else "missing",
            "permissions": list(auditor.permissions) if auditor else [],
            "memory_namespace": ROLE_AGENTS[ROLE_AUDITOR],
            "keywords": [],
        })
        return rows


# ------------------------------------------------------------ 流水线模板
@dataclass(frozen=True)
class PipelineStageSpec:
    name: str              # research | execute | audit
    title: str
    role: str              # specialist | auditor
    acceptance: tuple[str, ...]


@dataclass(frozen=True)
class PipelineTemplate:
    name: str
    title: str
    description: str
    stages: tuple[PipelineStageSpec, ...]
    acceptance: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "name": self.name, "title": self.title,
            "description": self.description,
            "stages": [{"name": s.name, "title": s.title,
                        "role": s.role,
                        "acceptance": list(s.acceptance)}
                       for s in self.stages],
            "acceptance": list(self.acceptance),
        }


_STAGE_ORDER = ("research", "execute", "audit")
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{2,63}")


def _text_list(value: Any, field_name: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > 16 \
            or any(not isinstance(v, str) or not v.strip()
                   or len(v) > 200 for v in value):
        raise CollaborationError(
            f"pipeline {field_name} must be a text list")
    return tuple(v.strip() for v in value)


def parse_pipeline_template(data: Any) -> PipelineTemplate:
    """校验流水线模板：三段顺序固定、审计段必须审计员角色。"""
    if not isinstance(data, dict):
        raise CollaborationError("pipeline template must be an object")
    unknown = set(data) - {"name", "title", "description", "stages",
                           "acceptance"}
    if unknown:
        raise CollaborationError(
            f"pipeline template unknown fields: {sorted(unknown)}")
    name = data.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise CollaborationError("pipeline template name invalid")
    title = data.get("title")
    description = data.get("description")
    if not isinstance(title, str) or not title.strip() \
            or len(title) > 80:
        raise CollaborationError("pipeline template title invalid")
    if not isinstance(description, str) or not description.strip() \
            or len(description) > 500:
        raise CollaborationError(
            "pipeline template description invalid")
    raw_stages = data.get("stages")
    if not isinstance(raw_stages, list) \
            or len(raw_stages) != len(_STAGE_ORDER):
        raise CollaborationError(
            "pipeline must have exactly research/execute/audit stages")
    stages = []
    for expected, raw in zip(_STAGE_ORDER, raw_stages):
        if not isinstance(raw, dict) \
                or set(raw) - {"name", "title", "role", "acceptance"}:
            raise CollaborationError("pipeline stage invalid")
        if raw.get("name") != expected:
            raise CollaborationError(
                f"pipeline stage order must be {_STAGE_ORDER}")
        stage_title = raw.get("title")
        if not isinstance(stage_title, str) \
                or not stage_title.strip() or len(stage_title) > 80:
            raise CollaborationError("pipeline stage title invalid")
        role = raw.get("role")
        expected_role = "auditor" if expected == "audit" \
            else "specialist"
        if role != expected_role:
            raise CollaborationError(
                f"pipeline {expected} stage role must be "
                f"{expected_role}")
        stages.append(PipelineStageSpec(
            expected, stage_title.strip(), role,
            _text_list(raw.get("acceptance"), "stage acceptance")))
    return PipelineTemplate(
        name, title.strip(), description.strip(), tuple(stages),
        _text_list(data.get("acceptance"), "acceptance"))


def load_pipeline_template(
        path: str | Path | None = None) -> PipelineTemplate:
    target = Path(path) if path else DEFAULT_PIPELINE_TEMPLATE
    if target.is_symlink() or not target.is_file():
        raise CollaborationError(
            f"pipeline template not found: {target.name}")
    if target.stat().st_size > MAX_TEMPLATE_BYTES:
        raise CollaborationError("pipeline template too large")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError,
            RecursionError) as exc:
        raise CollaborationError(
            "pipeline template unreadable") from exc
    return parse_pipeline_template(data)


DEFAULT_TEMPLATE = PipelineTemplate(
    name="research_execute_audit",
    title="研究→执行→审计协作流水线",
    description="专长角色先研究规划，再只读执行，最后审计员独立"
                "复核验收；未启用角色只规划不执行。",
    stages=(
        PipelineStageSpec(
            "research", "研究", "specialist",
            ("专长角色与能力明确", "研究产出非空")),
        PipelineStageSpec(
            "execute", "执行", "specialist",
            ("只读工具执行成功", "产出非空", "有审计记录")),
        PipelineStageSpec(
            "audit", "审计", "auditor",
            ("审计员给出 PASS/FAIL", "验收标记齐全")),
    ),
    acceptance=("三段产出齐全并逐段传递", "审计 PASS",
                "经验沉淀进执行角色记忆区"),
)


@dataclass(frozen=True)
class StageResult:
    name: str
    title: str
    agent_id: str
    status: str        # completed | planned_only | skipped | failed
    input_summary: str
    output: str
    checks: tuple[tuple[str, bool], ...] = ()
    audit_id: str | None = None

    def to_dict(self) -> dict:
        return {
            "name": self.name, "title": self.title,
            "agent_id": self.agent_id, "status": self.status,
            "input_summary": self.input_summary,
            "output": self.output[:2000],
            "checks": [[name, ok] for name, ok in self.checks],
            "audit_id": self.audit_id,
        }


@dataclass(frozen=True)
class PipelineResult:
    task_id: str
    status: str   # completed | planned_only | blocked | failed |
                  # audit_failed
    assignment: SpecialistAssignment
    stages: tuple[StageResult, ...]
    verdict: str | None
    output: str
    audit_id: str | None
    recalled_memory_ids: tuple[str, ...]
    summary: str

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id, "status": self.status,
            "assignment": self.assignment.to_dict(),
            "stages": [s.to_dict() for s in self.stages],
            "verdict": self.verdict, "output": self.output[:4000],
            "audit_id": self.audit_id,
            "recalled_memory_ids": list(self.recalled_memory_ids),
            "summary": self.summary,
        }

    def render(self) -> str:
        lines = [
            f"[协作流水线] {self.assignment.agent_name}"
            f"({self.assignment.agent_id}) · 领域 "
            f"{self.assignment.domain} · 模式 "
            f"{self.assignment.mode} · 状态 {self.status}"
            + (f" · 审计 {self.verdict}" if self.verdict else ""),
            self.summary,
        ]
        for stage in self.stages:
            lines.append(
                f"- {stage.title}({stage.name}) "
                f"{stage.agent_id}：{stage.status}")
        if self.output:
            preview = self.output[:3000]
            lines.append("--- 执行产出 ---")
            lines.append(preview)
        if self.audit_id:
            lines.append(f"审计记录: {self.audit_id}")
        return "\n".join(lines)


class CollaborationPipeline:
    """研究→执行→审计三段流水线；执行走既有只读闭环安全门。"""

    def __init__(self, *, runtime: AgentRuntime,
                 composite: CompositeAgentService,
                 memory: AgentMemoryStore,
                 coordinator: MultiAgentCoordinator,
                 template: PipelineTemplate = DEFAULT_TEMPLATE):
        self.runtime = runtime
        self.composite = composite
        self.memory = memory
        self.coordinator = coordinator
        self.router = SpecialistRouter(runtime)
        self.template = template

    def run(self, *, task_id: str, goal: str,
            domain: str | None = None,
            tool_id: str = "project.list_directory",
            arguments: dict[str, Any] | None = None,
            acceptance_markers: tuple[str, ...] = (),
            model_fixture: Any = None) -> PipelineResult:
        if not isinstance(task_id, str) or not task_id.strip():
            raise CollaborationError("task_id must not be empty")
        if not isinstance(tool_id, str) or not tool_id.strip():
            raise CollaborationError("tool_id must not be empty")
        if arguments is not None and not isinstance(arguments, dict):
            raise CollaborationError("arguments must be an object")
        if isinstance(acceptance_markers, str) or not isinstance(
                acceptance_markers, (tuple, list)):
            raise CollaborationError(
                "acceptance markers must be a tuple of text")
        if len(task_id) > 128:
            raise CollaborationError("task_id too long")
        # Re-validate template invariants even if constructed
        # directly (bypassing parse_pipeline_template).
        if tuple(s.name for s in self.template.stages) != _STAGE_ORDER \
                or not self.template.acceptance:
            raise CollaborationError("pipeline template invalid")
        if any(not isinstance(m, str) or not m
               for m in acceptance_markers):
            raise CollaborationError(
                "acceptance markers must be non-empty text")
        assignment = self.router.route(goal, domain=domain)
        specs = {s.name: s for s in self.template.stages}
        namespace = validate_memory_namespace(assignment.agent_id)

        def skipped(name: str, agent_id: str, why: str) -> StageResult:
            spec = specs[name]
            return StageResult(name, spec.title, agent_id, "skipped",
                               why, "")

        if assignment.mode == "blocked":
            stages = tuple(
                skipped(name, assignment.agent_id, assignment.reason)
                for name in _STAGE_ORDER)
            return PipelineResult(
                task_id, "blocked", assignment, stages, None, "",
                None, (), f"派单被拦截：{assignment.reason}")

        # ---- 研究段：角色记忆召回（本角色区+共享区）+ 专长规划
        recalled = self.memory.recall(
            assignment.goal, limit=5, namespace=namespace)
        recalled_ids = tuple(r.memory_id for r in recalled)
        if assignment.mode == "plan_only":
            plan = (
                f"{assignment.agent_name}研究规划（未执行）：围绕"
                f"「{assignment.goal}」以 {assignment.capability} "
                "方向分析；召回本角色+共享记忆 "
                f"{len(recalled)} 条。执行段需该角色启用并通过"
                "安全门后另行派单，当前只规划不执行。")
            research = StageResult(
                "research", specs["research"].title,
                assignment.agent_id, "planned_only",
                f"目标：{assignment.goal}", plan,
                (("专长角色与能力明确", True),
                 ("研究产出非空", bool(plan.strip()))))
            stages = (research,
                      skipped("execute", assignment.agent_id,
                              "角色未启用，只规划不执行"),
                      skipped("audit", ROLE_AGENTS[ROLE_AUDITOR],
                              "无执行产出可审计"))
            return PipelineResult(
                task_id, "planned_only", assignment, stages, None,
                plan, None, recalled_ids,
                f"{assignment.reason}；研究规划已生成，"
                "执行/审计段跳过。")

        plan_result = self.runtime.dispatch(
            assignment.agent_id, task_id=f"{task_id}:research",
            goal=f"研究规划：{assignment.goal}",
            capability=assignment.capability,
            memory_context=tuple(
                {"source": r.source, "content": r.content}
                for r in recalled))
        if plan_result.status != "planned_only" \
                or not plan_result.summary.strip():
            research = StageResult(
                "research", specs["research"].title,
                assignment.agent_id, "failed",
                f"目标：{assignment.goal}", plan_result.summary,
                (("专长角色与能力明确", True),
                 ("研究产出非空", False)))
            stages = (research,
                      skipped("execute", assignment.agent_id,
                              "研究段未通过"),
                      skipped("audit", ROLE_AGENTS[ROLE_AUDITOR],
                              "研究段未通过"))
            return PipelineResult(
                task_id, "failed", assignment, stages, None, "",
                None, recalled_ids,
                f"研究段失败：{plan_result.status}")
        research = StageResult(
            "research", specs["research"].title, assignment.agent_id,
            "completed", f"目标：{assignment.goal}",
            plan_result.summary,
            (("专长角色与能力明确", True),
             ("研究产出非空", True)))

        # ---- 执行段：能力校验不变（只读工具需 project.read）
        agent = self.runtime.agents[assignment.agent_id]
        if TOOL_EXECUTION_CAPABILITY not in agent.permissions:
            execute = StageResult(
                "execute", specs["execute"].title,
                assignment.agent_id, "failed",
                f"研究产出：{research.output[:200]}", "",
                (("只读工具执行成功", False),
                 ("产出非空", False), ("有审计记录", False)))
            stages = (research, execute,
                      skipped("audit", ROLE_AGENTS[ROLE_AUDITOR],
                              "执行段能力不足"))
            return PipelineResult(
                task_id, "blocked", assignment, stages, None, "",
                None, recalled_ids,
                f"执行被拦截：{assignment.agent_name} 无 "
                f"{TOOL_EXECUTION_CAPABILITY} 能力，只读工具"
                "不可执行（不换角色绕过）。")
        composite_result = self.composite.run_composite(
            task_id=f"{task_id}:execute",
            goal=assignment.goal, tool_id=tool_id,
            arguments=dict(arguments or {}),
            model_fixture=model_fixture,
            executor_agent=assignment.agent_id,
            tags=["collaboration", assignment.domain],
            memory_namespace=namespace,
            # Experience is stored only after the pipeline audit
            # stage passes, never before it.
            store_experience=False)
        execute_ok = composite_result.status == "completed"
        execute = StageResult(
            "execute", specs["execute"].title, assignment.agent_id,
            "completed" if execute_ok else "failed",
            f"研究产出：{research.output[:200]}",
            composite_result.output,
            (("只读工具执行成功", execute_ok),
             ("产出非空", bool(composite_result.output.strip())),
             ("有审计记录", bool(composite_result.audit_id))),
            audit_id=composite_result.audit_id)
        if not execute_ok:
            stages = (research, execute,
                      skipped("audit", ROLE_AGENTS[ROLE_AUDITOR],
                              "执行段未成功"))
            return PipelineResult(
                task_id, "failed", assignment, stages,
                composite_result.verdict, composite_result.output,
                composite_result.audit_id, recalled_ids,
                f"执行段未成功：{composite_result.summary}")

        # ---- 审计段：审计员独立复核段间产出与验收标记
        envelope = TaskEnvelope(
            envelope_id=f"{task_id}:pipeline-audit",
            from_role=ROLE_GENERAL_MANAGER, to_role=ROLE_AUDITOR,
            goal=f"复核协作流水线「{assignment.goal}」三段产出",
            capability="task.review",
            context={"parent_task_id": task_id,
                     "specialist": assignment.agent_id,
                     "research_output": research.output[:500]},
            acceptance=self.template.acceptance,
            parent_task_id=task_id)
        self.coordinator.delegate(envelope)
        verdict = self.coordinator.audit_review(
            envelope, output=composite_result.output,
            audit_id=composite_result.audit_id,
            required_markers=tuple(acceptance_markers))
        audit_ok = verdict.verdict == "PASS"
        audit = StageResult(
            "audit", specs["audit"].title,
            ROLE_AGENTS[ROLE_AUDITOR],
            "completed" if audit_ok else "failed",
            f"执行产出（审计 {composite_result.audit_id}）+"
            f"研究产出 {len(research.output)} 字",
            verdict.summary,
            (("审计员给出 PASS/FAIL", True),
             ("验收标记齐全", audit_ok)))
        stages = (research, execute, audit)
        if not audit_ok:
            return PipelineResult(
                task_id, "audit_failed", assignment, stages,
                verdict.verdict, composite_result.output,
                composite_result.audit_id, recalled_ids,
                "审计段未通过：验收标记缺失或产出不完整。")
        self.memory.remember(
            f"协作流水线「{assignment.goal}」研究→执行→审计 PASS；"
            f"产出摘要：{composite_result.output[:200]}",
            tags=["collaboration", assignment.domain, "experience"],
            importance=0.7, source=f"pipeline:{task_id}",
            namespace=namespace)
        return PipelineResult(
            task_id, "completed", assignment, stages, "PASS",
            composite_result.output, composite_result.audit_id,
            recalled_ids,
            f"协作流水线完成：{assignment.agent_name}研究→执行→"
            "审计员复核 PASS，经验沉淀进"
            f" {namespace} 记忆区。")
