"""Trusted factory for the three bounded project read-only tools."""
from __future__ import annotations

from pathlib import Path
from typing import Mapping

from .isolated_worker import HandlerRef
from .production_tool_executor import GatewayServiceHostExecutor
from .registry import Agent
from .tool_gateway import ToolGateway, ToolSpec


_PROJECT_HANDLERS = {
    "project.list_directory": HandlerRef("xg_platform.project_readonly_handlers", "list_directory"),
    "project.read_text": HandlerRef("xg_platform.project_readonly_handlers", "read_text"),
    "project.read_test_result": HandlerRef("xg_platform.project_readonly_handlers", "read_test_result"),
}
_PROJECT_SPECS = (
    ToolSpec("project.list_directory", "List safe project directory entries", "project.read",
             "read_only", {"path": "string"}, max_output_chars=64_000, timeout_seconds=10),
    ToolSpec("project.read_text", "Read a bounded UTF-8 project text file", "project.read",
             "read_only", {"path": "string"}, max_output_chars=64_000, timeout_seconds=10),
    ToolSpec("project.read_test_result", "Read a bounded test result text file", "project.read",
             "read_only", {"path": "string"}, max_output_chars=64_000, timeout_seconds=10),
)


def create_project_readonly_gateway(*, host, audit_database: str | Path,
                                    agents: Mapping[str, Agent],
                                    ) -> ToolGateway:
    """Compose ToolGateway with the production Guardian host; process launch remains per-call."""
    executor = GatewayServiceHostExecutor(host, _PROJECT_HANDLERS)
    executor.establish_service_identity()
    root = Path(__file__).resolve().parents[2]
    return ToolGateway(_PROJECT_SPECS, _PROJECT_HANDLERS, audit_database,
                       agents=agents, import_root=root, worker_executor=executor)
