"""只规划的多智能体协作：规则拆解、权限校验、分派预览与结果汇总。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .agent_runtime import AgentRuntime


@dataclass(frozen=True)
class SubtaskSpec:
    subtask_id: str
    agent_id: str
    goal: str
    capability: str


@dataclass(frozen=True)
class CollaborationResult:
    task_id: str
    status: str
    subtasks: tuple[dict, ...]
    summary: str
    execution_started: bool = False


class RuleBasedTaskDecomposer:
    """基于关键词的可预测拆解器；只选择角色，不授予或提升权限。"""

    RULES = (
        ("engineering", "tests.run", ("代码", "程序", "测试", "bug", "架构", "项目结构", "开发")),
        ("global_intelligence", "research.public", ("市场", "宏观", "政策", "情报", "新闻", "行业研究")),
        ("quant_research", "research.quant", ("量化", "回测", "交易策略", "策略研究", "行情")),
        ("computer_automation", "computer.read", ("电脑", "桌面", "文件整理", "本地文件", "自动化")),
        ("business_operations", "content.draft", ("运营", "推广", "文案", "营销", "内容")),
    )

    DOMAIN_DEFAULTS = {
        "intelligence": ("global_intelligence", "research.public"),
        "quant": ("quant_research", "research.quant"),
        "engineering": ("engineering", "project.read"),
        "computer": ("computer_automation", "computer.read"),
        "business": ("business_operations", "content.draft"),
    }

    def __init__(self, runtime: AgentRuntime):
        self.runtime = runtime

    def decompose(self, goal: str, domain: str = "general") -> tuple[SubtaskSpec, ...]:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("Task goal must not be empty")
        selected: list[tuple[str, str, str]] = []
        lowered = goal.casefold()
        for agent_id, capability, keywords in self.RULES:
            if any(word.casefold() in lowered for word in keywords):
                selected.append((agent_id, capability, self.runtime.agents[agent_id].name))
        if not selected and domain in self.DOMAIN_DEFAULTS:
            agent_id, capability = self.DOMAIN_DEFAULTS[domain]
            selected.append((agent_id, capability, self.runtime.agents[agent_id].name))
        if not selected:
            selected.append(("commander", "task.summarize", self.runtime.agents["commander"].name))

        return tuple(
            SubtaskSpec(
                subtask_id=f"subtask_{index:02d}",
                agent_id=agent_id,
                goal=f"{name}负责：{goal.strip()}",
                capability=capability,
            )
            for index, (agent_id, capability, name) in enumerate(selected, start=1)
        )


class CollaborationService:
    """不会启动工具或副作用，只调用 AgentRuntime 的安全规划处理器。"""

    BLOCKED_STATUSES = {
        "blocked_unknown_agent", "blocked_agent_disabled", "blocked_policy_agent",
        "blocked_capability", "blocked_handler_missing",
        "blocked_invalid_handler_result",
    }

    def __init__(self, runtime: AgentRuntime):
        self.runtime = runtime

    def coordinate(
        self,
        task_id: str,
        goal: str,
        subtasks: Iterable[SubtaskSpec],
        *,
        memory_context: tuple[dict, ...] = (),
    ) -> CollaborationResult:
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("Task ID must not be empty")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("Task goal must not be empty")

        specs = tuple(subtasks)
        if not specs:
            raise ValueError("At least one subtask is required")

        seen: set[str] = set()
        outcomes: list[dict] = []
        for spec in specs:
            if not isinstance(spec, SubtaskSpec):
                raise TypeError("Every subtask must be a SubtaskSpec")
            if not isinstance(spec.subtask_id, str) or not spec.subtask_id.strip():
                raise ValueError("Subtask IDs must be non-empty strings")
            if spec.subtask_id in seen:
                raise ValueError("Subtask IDs must be unique")
            seen.add(spec.subtask_id)
            if (not isinstance(spec.agent_id, str) or not spec.agent_id.strip()
                    or not isinstance(spec.goal, str) or not spec.goal.strip()
                    or not isinstance(spec.capability, str) or not spec.capability.strip()):
                raise ValueError("Subtask agent, goal and capability must not be empty")

            result = self.runtime.dispatch(
                spec.agent_id, task_id=f"{task_id}:{spec.subtask_id}",
                goal=spec.goal, capability=spec.capability,
                memory_context=memory_context,
            )
            valid = (
                result.agent_id == spec.agent_id
                and result.status == "planned_only"
                and result.capability_used == spec.capability
                and isinstance(result.summary, str)
                and bool(result.summary.strip())
                and result.execution_started is False
            )
            if valid:
                status, summary = "planned_only", result.summary
            elif result.status in self.BLOCKED_STATUSES and result.execution_started is False:
                status, summary = result.status, result.summary
            else:
                status, summary = "blocked_invalid_outcome", "子任务结果未通过协作层校验，已丢弃。"

            outcomes.append({
                "subtask_id": spec.subtask_id, "agent_id": spec.agent_id,
                "capability": spec.capability, "status": status,
                "summary": summary, "execution_started": False,
            })

        planned = sum(item["status"] == "planned_only" for item in outcomes)
        blocked = len(outcomes) - planned
        overall = "planned_only" if blocked == 0 else "partially_blocked" if planned else "blocked"
        summary = (
            f"总任务“{goal.strip()}”已拆分为 {len(outcomes)} 个有序子任务；"
            f"{planned} 个生成规划预览，{blocked} 个因权限或安全校验未能分派。"
            "所有结果均为预览，未执行任何操作。"
        )
        return CollaborationResult(
            task_id=task_id, status=overall, subtasks=tuple(outcomes),
            summary=summary, execution_started=False,
        )
