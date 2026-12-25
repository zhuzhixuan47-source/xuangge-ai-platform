"""带角色权限校验的共享项目记忆访问层。"""
from pathlib import Path

from .memory_store import ProjectMemory
from .registry import load_registry


class SharedMemoryService:
    """记忆读写必须由注册表显式授权；不自动采集对话或密钥。"""

    def __init__(self, registry_path: str | Path, memory: ProjectMemory):
        self.agents = load_registry(registry_path)
        self.memory = memory

    def _authorize(self, actor_id: str, permission: str) -> None:
        agent = self.agents.get(actor_id)
        if agent is None:
            raise PermissionError("Unknown agent")
        if not agent.enabled:
            raise PermissionError("Agent is disabled")
        if permission not in agent.permissions:
            raise PermissionError("Memory permission denied")

    def search(self, actor_id: str, query: str, *,
               category: str | None = None, limit: int = 20) -> list[dict]:
        self._authorize(actor_id, "memory.read")
        return self.memory.search(query, category=category, limit=limit)

    def list_recent(self, actor_id: str, *, limit: int = 20) -> list[dict]:
        self._authorize(actor_id, "memory.read")
        return self.memory.list_recent(limit=limit)

    def add(self, actor_id: str, category: str, content: str, *,
            source: str, tags: list[str] | None = None) -> dict:
        self._authorize(actor_id, "memory.write")
        return self.memory.add(category, content, source=source, tags=tags)
