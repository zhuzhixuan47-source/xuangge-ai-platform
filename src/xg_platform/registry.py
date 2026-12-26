"""静态智能体注册表：只描述角色和权限，不执行工具。

``enabled`` 严格 bool（安全审计 A）：JSON 里写 ``"false"``/``"true"``
字符串或 1/0 都是配置错误，fail-closed 报错，绝不靠 truthiness 把
智能体启用。缺失 enabled 视为禁用（与既有注册表兼容）。
"""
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

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ValueError("agent enabled must be bool")
        if self.mode not in {"orchestrator", "specialist", "policy"}:
            raise ValueError("agent mode invalid")
        if self.id == "safety_supervisor" and self.mode != "policy":
            raise ValueError(
                "safety_supervisor must stay policy mode (auditor)")


def load_registry(path: str | Path) -> dict[str, Agent]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) \
            or type(raw.get("schema_version")) is not int \
            or raw.get("schema_version") != 1 \
            or not isinstance(raw.get("agents"), list):
        raise ValueError("Unsupported agent registry schema")

    registry: dict[str, Agent] = {}
    for item in raw["agents"]:
        if not isinstance(item, dict):
            raise ValueError("Agent entries must be objects")
        agent_id = item.get("id")
        if not isinstance(agent_id, str) or not agent_id.strip() or agent_id in registry:
            raise ValueError("Agent IDs must be unique non-empty strings")
        permissions = item.get("permissions", [])
        if not isinstance(permissions, list) or not all(isinstance(p, str) for p in permissions):
            raise ValueError(f"Invalid permissions for agent: {agent_id}")
        mode = item.get("mode")
        if mode not in {"orchestrator", "specialist", "policy"}:
            raise ValueError(f"Invalid mode for agent: {agent_id}")
        enabled = item.get("enabled", False)
        if type(enabled) is not bool:
            raise ValueError(
                f"Invalid enabled for agent: {agent_id} "
                "(must be JSON true/false, not a string/number)")
        name = item.get("name", agent_id)
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"Invalid name for agent: {agent_id}")
        registry[agent_id] = Agent(
            id=agent_id,
            name=name,
            enabled=enabled,
            mode=mode,
            permissions=tuple(permissions),
        )
    if "commander" not in registry or "safety_supervisor" not in registry:
        raise ValueError("Commander and safety supervisor are mandatory")
    return registry
