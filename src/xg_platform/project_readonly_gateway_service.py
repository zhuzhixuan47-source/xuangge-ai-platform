"""Explicit composition root for the bounded project read-only Gateway service.

This module does not install/register a Windows service or start a listener.
It is intended to be called by a separately provisioned SCM service process.
Worker creation is hard-disabled in this composition root until the independent
Windows identity/Pipe acceptance gate and deployment approval have passed.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .gateway_service_host import GatewayServiceHost
from .isolated_worker import HandlerRef
from .project_readonly_gateway import create_project_readonly_gateway
from .registry import Agent
from .windows_gateway_host_adapter import Win32GatewayHostAdapter


_PROJECT_HANDLERS = {
    "project.list_directory": HandlerRef("xg_platform.project_readonly_handlers", "list_directory"),
    "project.read_text": HandlerRef("xg_platform.project_readonly_handlers", "read_text"),
    "project.read_test_result": HandlerRef("xg_platform.project_readonly_handlers", "read_test_result"),
}
_SERVICE_HANDLER_ALLOWLIST = {
    f"{ref.module}:{ref.function}": (ref.module, ref.function)
    for ref in _PROJECT_HANDLERS.values()
}


@dataclass(frozen=True)
class ProjectReadonlyGatewayService:
    """Owned composition; shutdown drains Guardian-owned Worker resources."""

    gateway: object
    host: GatewayServiceHost
    adapter: Win32GatewayHostAdapter

    def shutdown(self) -> tuple[int, int]:
        return self.host.shutdown()


def create_project_readonly_gateway_service(
    *,
    audit_database: str | Path,
    agents: Mapping[str, Agent],
    project_root: str | Path | None = None,
) -> ProjectReadonlyGatewayService:
    """Build the three-tool composition under its pinned Windows service identity.

    Identity establishment is performed by the existing trusted gateway
    factory. No process, Pipe, listener, SCM registration, or network endpoint
    is created during import or composition. Process creation is deliberately
    fixed to False here; a future approved deployer must use a separate, audited
    activation path rather than changing this safe default.
    """
    root = Path(project_root).resolve(strict=True) if project_root is not None else Path(__file__).resolve().parents[2]
    adapter = Win32GatewayHostAdapter(
        project_root=root,
        allow_process_creation=False,
    )
    host = GatewayServiceHost(adapter, allowed_handlers=_SERVICE_HANDLER_ALLOWLIST)
    gateway = create_project_readonly_gateway(
        host=host,
        audit_database=audit_database,
        agents=agents,
    )
    return ProjectReadonlyGatewayService(gateway=gateway, host=host, adapter=adapter)
