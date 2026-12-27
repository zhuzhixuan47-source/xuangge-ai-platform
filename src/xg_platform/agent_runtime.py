"""受限专业智能体运行框架。当前只生成规划，不调用工具或执行副作用。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .registry import Agent, load_registry


@dataclass(frozen=True)
class AgentRequest:
    task_id: str
    goal: str
    capability: str
    memory_context: tuple[dict, ...] = ()


@dataclass(frozen=True)
class AgentResult:
    agent_id: str
    status: str
    summary: str
    capability_used: str | None
    execution_started: bool = False


class AgentHandler(Protocol):
    def handle(self, agent: Agent, request: AgentRequest) -> AgentResult:
        """Return a plan-only result; implementations must not perform side effects."""


class SafePlanningAgent:
    """通用规划处理器：只整理任务意图，不访问文件、网络或外部工具。"""

    def handle(self, agent: Agent, request: AgentRequest) -> AgentResult:
        context_note = ""
        if request.memory_context:
            sources = ", ".join(
                str(item.get("source", "unknown")) for item in request.memory_context[:3]
            )
            context_note = (
                f"；参考了 {len(request.memory_context)} 条项目记忆"
                f"（来源：{sources}）"
            )
        summary = (
            f"{agent.name}规划预览：围绕“{request.goal.strip()}”"
            f"开展 {request.capability} 方向的分析{context_note}；"
            "当前仅生成计划，实际执行需另行通过安全检查与授权。"
        )
        return AgentResult(
            agent_id=agent.id,
            status="planned_only",
            summary=summary,
            capability_used=request.capability,
            execution_started=False,
        )


class AgentRuntime:
    """权限最小化的 agent dispatcher；不允许模型或 agent 自行提升权限。"""

    def __init__(self, registry_path: str | Path,
                 handlers: dict[str, AgentHandler] | None = None):
        self.registry_path = Path(registry_path)
        self.agents = load_registry(self.registry_path)
        # 只有未传 handlers（None）才装默认规划处理器；显式传入的
        # 注册表（包括空 dict）原样保留，空注册表派发应被
        # blocked_handler_missing 拒绝，不得悄悄回退默认处理器。
        self.handlers = {
            agent_id: SafePlanningAgent()
            for agent_id, agent in self.agents.items()
            if agent.mode in {"orchestrator", "specialist"}
        } if handlers is None else handlers

    def dispatch(self, agent_id: str, *, task_id: str, goal: str,
                 capability: str | None = None,
                 memory_context: tuple[dict, ...] = ()) -> AgentResult:
        agent = self.agents.get(agent_id)
        if agent is None:
            return AgentResult(agent_id, "blocked_unknown_agent",
                               "未注册的智能体，已拒绝派发。", None)
        if not agent.enabled:
            return AgentResult(agent_id, "blocked_agent_disabled",
                               "该智能体尚未启用，已拒绝派发。", None)
        if agent.mode == "policy":
            return AgentResult(agent_id, "blocked_policy_agent",
                               "安全监督角色不能作为普通任务执行器。", None)
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("Task goal must not be empty")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("Task ID must not be empty")
        # 接口契约：capability=None 表示未指定，用该智能体首个授权
        # 能力；显式传入空字符串/空白/非字符串是无效请求，必须
        # fail-closed 拒绝，不得用 `or` 回退到默认权限（GPT 审阅
        # 补充问题 5，与 handlers 显式 {} 同口径）。
        if capability is not None and (
                not isinstance(capability, str) or not capability.strip()):
            return AgentResult(agent_id, "blocked_capability",
                               "显式传入的能力为空或无效，已拒绝派发。", None)
        chosen = capability if capability is not None else (
            agent.permissions[0] if agent.permissions else None)
        if not chosen or chosen not in agent.permissions:
            return AgentResult(agent_id, "blocked_capability",
                               "请求能力不在该智能体授权范围内。", None)
        handler = self.handlers.get(agent_id)
        if handler is None:
            return AgentResult(agent_id, "blocked_handler_missing",
                               "该智能体没有已注册的安全处理器。", chosen)
        request = AgentRequest(
            task_id=task_id, goal=goal.strip(), capability=chosen,
            memory_context=tuple(memory_context),
        )
        result = handler.handle(agent, request)
        if not isinstance(result, AgentResult) or result.agent_id != agent_id or result.execution_started:
            return AgentResult(agent_id, "blocked_invalid_handler_result",
                               "处理器返回不符合安全约束，结果已丢弃。", chosen)
        return result
