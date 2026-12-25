"""静态智能体注册表：只描述角色和权限，不执行工具。"""
from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class Agent:
    id: str
    name: str
    enabled: bool
    mode: str
    permissions: tuple[str, ...]


def load_registry(path: str | Path) -> dict[str, Agent]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if raw.get("schema_version") != 1 or not isinstance(raw.get("agents"), list):
        raise ValueError("Unsupported agent registry schema")

    registry: dict[str, Agent] = {}
    for item in raw["agents"]:
        agent_id = item.get("id")
        if not isinstance(agent_id, str) or not agent_id.strip() or agent_id in registry:
            raise ValueError("Agent IDs must be unique non-empty strings")
        permissions = item.get("permissions", [])
        if not isinstance(permissions, list) or not all(isinstance(p, str) for p in permissions):
            raise ValueError(f"Invalid permissions for agent: {agent_id}")
        mode = item.get("mode")
        if mode not in {"orchestrator", "specialist", "policy"}:
            raise ValueError(f"Invalid mode for agent: {agent_id}")
        registry[agent_id] = Agent(
            id=agent_id,
            name=str(item.get("name", agent_id)),
            enabled=bool(item.get("enabled", False)),
            mode=mode,
            permissions=tuple(permissions),
        )
    if "commander" not in registry or "safety_supervisor" not in registry:
        raise ValueError("Commander and safety supervisor are mandatory")
    return registry
