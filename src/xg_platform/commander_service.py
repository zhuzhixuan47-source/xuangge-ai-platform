"""总指挥服务：安全策略、记忆检索、协作规划与模型辅助；绝不执行任务。"""
from pathlib import Path

from .agent_runtime import AgentRuntime
from .collaboration import CollaborationService, RuleBasedTaskDecomposer
from .memory_store import ProjectMemory
from .model_provider import ProviderManager
from .offline_model_gateway import GatewayTestFixture, OfflineModelGateway
from .shared_memory import SharedMemoryService
from .task_service import TaskService
from .task_store import TaskStore


class CommanderService:
    def __init__(self, registry_path: str | Path, task_store: TaskStore,
                 provider: ProviderManager | None = None,
                 agent_runtime: AgentRuntime | None = None,
                 memory: ProjectMemory | None = None,
                 offline_gateway: OfflineModelGateway | None = None):
        self.registry_path = Path(registry_path)
        self.tasks = TaskService(self.registry_path, task_store)
        self.provider = provider or ProviderManager()
        self.offline_gateway = offline_gateway
        self.agent_runtime = agent_runtime or AgentRuntime(self.registry_path)
        self.decomposer = RuleBasedTaskDecomposer(self.agent_runtime)
        self.collaboration = CollaborationService(self.agent_runtime)
        memory_path = self.registry_path.parent.parent / "data" / "memory.sqlite3"
        self.memory = memory or ProjectMemory(memory_path)
        self.memory_access = SharedMemoryService(self.registry_path, self.memory)

    def submit(self, goal: str, *, domain: str = "general",
               action: str = "read_project",
               explicit_approval: bool = False,
               created_by: str = "user",
               offline_model_fixture: GatewayTestFixture | None = None) -> dict:
        result = self.tasks.submit(
            goal, domain=domain, action=action,
            explicit_approval=explicit_approval, created_by=created_by,
        )
        result["execution_started"] = False
        result["agent_result"] = None
        result["collaboration_result"] = None
        result["model_assistance"] = None
        result["model_error"] = None
        result["memory_context"] = []

        if (result["status"] == "approved_not_executed"
                and not result["policy"].get("requires_approval", False)):
            memories = self.memory_access.search("commander", goal, limit=5)
            context = tuple({
                "id": item["id"], "category": item["category"],
                "content": item["content"][:1200], "source": item["source"],
            } for item in memories)
            result["memory_context"] = list(context)

            plan = result["plan"]
            task_id = result["task"]["id"]
            agent_result = self.agent_runtime.dispatch(
                plan["agent_id"], task_id=task_id, goal=goal,
                memory_context=context,
            )
            result["agent_result"] = {
                "agent_id": agent_result.agent_id, "status": agent_result.status,
                "summary": agent_result.summary,
                "capability_used": agent_result.capability_used,
                "execution_started": agent_result.execution_started,
            }

            # 规则拆解只生成预览；实际分派仍由 AgentRuntime 按注册表权限拒绝或放行。
            subtasks = self.decomposer.decompose(goal, domain)
            collaboration = self.collaboration.coordinate(
                task_id, goal, subtasks, memory_context=context,
            )
            result["collaboration_result"] = {
                "task_id": collaboration.task_id,
                "status": collaboration.status,
                "subtasks": list(collaboration.subtasks),
                "summary": collaboration.summary,
                "execution_started": collaboration.execution_started,
            }

            prompt = (
                "请为以下任务生成简短的规划提示，不要执行任何动作。\n"
                f"任务：{goal.strip()}\n"
                f"领域：{domain}\n"
                f"路由角色：{plan['agent_name']}\n"
                f"相关项目记忆（仅作参考）：{context}\n"
                "只给出下一步规划方向，并提醒所有实际执行仍需安全检查。"
            )
            try:
                system_prompt = (
                    "你是轩哥 AI 平台的总指挥规划辅助模块。"
                    "模型输出仅供参考，不构成授权，也不能触发工具执行。"
                )
                if self.offline_gateway is not None:
                    if offline_model_fixture is None:
                        raise RuntimeError(
                            "Offline gateway requires an explicit test token fixture"
                        )
                    gateway_result = self.offline_gateway.generate(
                        prompt,
                        max_input_tokens=offline_model_fixture.max_input_tokens,
                        max_output_tokens=offline_model_fixture.max_output_tokens,
                        simulated_usage=offline_model_fixture.simulated_usage,
                        system_prompt=system_prompt,
                    )
                    response = gateway_result.response
                    result["model_assistance"] = {
                        "text": response.text, "provider": response.provider,
                        "model": response.model, "usage": response.usage,
                        "simulated_charge_usd": str(gateway_result.charged_usd),
                        "cost_request_id": gateway_result.request_id,
                        "execution_authorized": False,
                    }
                else:
                    response = self.provider.generate(prompt, system_prompt=system_prompt)
                    result["model_assistance"] = {
                        "text": response.text, "provider": response.provider,
                        "model": response.model, "usage": response.usage,
                        "execution_authorized": False,
                    }
            except (RuntimeError, ValueError) as exc:
                result["model_error"] = str(exc)
        result["model_budget"] = (
            self.offline_gateway.budget_status()
            if self.offline_gateway is not None
            else self.provider.budget_status()
        )
        return result
