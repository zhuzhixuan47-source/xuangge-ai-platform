"""规则式总指挥路由原型；不调用模型、不启动工具。"""
from pathlib import Path

from .registry import load_registry

DOMAIN_AGENT = {
    "general": "commander",
    "intelligence": "global_intelligence",
    "quant": "quant_research",
    "engineering": "engineering",
    "computer": "computer_automation",
    "business": "business_operations",
}


class Orchestrator:
    def __init__(self, registry_path: str | Path):
        self.agents = load_registry(registry_path)

    def plan(self, goal: str, domain: str = "general") -> dict:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("Task goal must not be empty")
        if domain not in DOMAIN_AGENT:
            raise ValueError("Unknown task domain")
        agent_id = DOMAIN_AGENT[domain]
        agent = self.agents[agent_id]
        return {
            "goal": goal.strip(),
            "domain": domain,
            "agent_id": agent_id,
            "agent_name": agent.name,
            "status": "ready_for_assignment" if agent.enabled else "planned_not_executable",
            "reason": None if agent.enabled else "agent_not_enabled_yet",
            "safety_review": "required",
        }
