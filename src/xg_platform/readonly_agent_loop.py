"""AgentRuntime minimal read-only integration loop (offline, fail-closed).

Flow: AgentRuntime permission/planning check -> Mock model planning through
the cost-gated OfflineModelGateway (model output never authorizes anything)
-> ToolGateway one-use approval ticket -> isolated child-process execution of
an allowlisted read-only project handler -> audit row -> result.

Write operations and non-allowlisted tools are refused before any ticket is
issued. The production path remains the Guardian-host executor
(project_readonly_gateway.create_project_readonly_gateway); the subprocess
executor here is the offline/dev equivalent restricted to the same static
handler registry, and it never starts a Listener or service.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .agent_runtime import AgentRuntime
from .isolated_worker import HandlerRef, WorkerError, WorkerResult, WorkerTimeoutError
from .offline_model_gateway import GatewayTestFixture, OfflineModelGateway
from .plugins import (
    ALLOWED_PLUGIN_CAPABILITIES, BUILTIN_PLUGIN_HANDLERS, PluginError,
    RESERVED_TOOL_PREFIXES,
)
from .registry import Agent
from .tool_gateway import ToolDeniedError, ToolGateway, ToolSpec
from .worker_handler_registry import STATIC_HANDLER_REGISTRY

READONLY_TOOL_IDS = frozenset({
    "project.list_directory",
    "project.read_text",
    "project.read_test_result",
    "project.search_files",
    "project.grep_files",
    "project.git_status",
    "project.system_info",
    "doc.parse",
    "data.analyze",
})
WEB_CAPABILITY = "web.read"
WEB_TOOL_IDS = frozenset({"web.fetch"})
CODE_CAPABILITY = "code.run"
TEST_CAPABILITY = "tests.run"
SANDBOX_TOOL_IDS = frozenset({"code.run", "test.run"})
WRITE_CAPABILITY = "project.write"
WRITE_TOOL_IDS = frozenset({"project.write_text"})
READONLY_CAPABILITY = "project.read"
OKX_CAPABILITY = "okx.readonly"
OKX_TOOL_IDS = frozenset({"okx.query"})
PAPER_CAPABILITY = "paper.trade"
PAPER_TOOL_IDS = frozenset({"paper.trade"})
_TOOL_CAPABILITIES = {tool: READONLY_CAPABILITY for tool in READONLY_TOOL_IDS}
_TOOL_CAPABILITIES.update({tool: OKX_CAPABILITY for tool in OKX_TOOL_IDS})
_TOOL_CAPABILITIES.update({tool: PAPER_CAPABILITY for tool in PAPER_TOOL_IDS})
_TOOL_CAPABILITIES.update({tool: WRITE_CAPABILITY for tool in WRITE_TOOL_IDS})
_TOOL_CAPABILITIES.update({tool: WEB_CAPABILITY for tool in WEB_TOOL_IDS})
_TOOL_CAPABILITIES.update({"code.run": CODE_CAPABILITY,
                           "test.run": TEST_CAPABILITY})
# Paper tools are simulated (local virtual account only), never read_only
# in disguise and never a real write path.
_TOOL_RISKS = {tool: "read_only"
               for tool in READONLY_TOOL_IDS | OKX_TOOL_IDS | WEB_TOOL_IDS}
_TOOL_RISKS.update({tool: "simulated" for tool in PAPER_TOOL_IDS})
_TOOL_RISKS.update({tool: "write_approved" for tool in WRITE_TOOL_IDS})
_TOOL_RISKS.update({tool: "sandboxed" for tool in SANDBOX_TOOL_IDS})

_PROJECT_HANDLERS = {
    "project.list_directory": HandlerRef(
        "xg_platform.project_readonly_handlers", "list_directory"),
    "project.read_text": HandlerRef(
        "xg_platform.project_readonly_handlers", "read_text"),
    "project.read_test_result": HandlerRef(
        "xg_platform.project_readonly_handlers", "read_test_result"),
    "project.search_files": HandlerRef(
        "xg_platform.extended_readonly_handlers", "search_files"),
    "project.grep_files": HandlerRef(
        "xg_platform.extended_readonly_handlers", "grep_files"),
    "project.git_status": HandlerRef(
        "xg_platform.extended_readonly_handlers", "git_status"),
    "project.system_info": HandlerRef(
        "xg_platform.extended_readonly_handlers", "system_info"),
    "doc.parse": HandlerRef("xg_platform.document_tools", "doc_parse"),
    "data.analyze": HandlerRef(
        "xg_platform.document_tools", "data_analyze"),
}
_WRITE_HANDLERS = {
    "project.write_text": HandlerRef(
        "xg_platform.write_approval", "execute_approved_write"),
}
_WRITE_SPECS = (
    ToolSpec("project.write_text",
             "Execute one human-approved file write from the approval "
             "queue (pending/rejected/expired requests never write)",
             WRITE_CAPABILITY, "write_approved",
             {"request_id": "string", "approval_db": "string"},
             max_output_chars=64_000, timeout_seconds=10),
)
_PROJECT_SPECS = (
    ToolSpec("project.list_directory", "List safe project directory entries",
             READONLY_CAPABILITY, "read_only", {"path": "string"},
             max_output_chars=64_000, timeout_seconds=10),
    ToolSpec("project.read_text", "Read a bounded UTF-8 project text file",
             READONLY_CAPABILITY, "read_only", {"path": "string"},
             max_output_chars=64_000, timeout_seconds=10),
    ToolSpec("project.read_test_result", "Read a bounded test result text file",
             READONLY_CAPABILITY, "read_only", {"path": "string"},
             max_output_chars=64_000, timeout_seconds=10),
    ToolSpec("project.search_files", "Glob-search project files (bounded)",
             READONLY_CAPABILITY, "read_only",
             {"pattern": "string", "path": "string"},
             max_output_chars=64_000, timeout_seconds=10),
    ToolSpec("project.grep_files", "Literal-text grep in project files",
             READONLY_CAPABILITY, "read_only",
             {"query": "string", "path": "string"},
             max_output_chars=64_000, timeout_seconds=10),
    ToolSpec("project.git_status", "Read-only git status summary",
             READONLY_CAPABILITY, "read_only", {"path": "string"},
             max_output_chars=64_000, timeout_seconds=15),
    ToolSpec("project.system_info", "Read-only system information",
             READONLY_CAPABILITY, "read_only", {},
             max_output_chars=64_000, timeout_seconds=10),
    ToolSpec("doc.parse",
             "Structured read-only document parse (Markdown outline, "
             "CSV table stats, JSON shape, log error aggregation)",
             READONLY_CAPABILITY, "read_only", {"path": "string"},
             max_output_chars=64_000, timeout_seconds=10),
    ToolSpec("data.analyze",
             "CSV numeric column analysis (stats/trend/anomalies, "
             "pure stdlib, read-only)",
             READONLY_CAPABILITY, "read_only",
             {"path": "string", "column": "string"},
             max_output_chars=64_000, timeout_seconds=10),
)


class SubprocessReadOnlyExecutor:
    """Runs static-registry handlers in a bounded child process (offline).

    R8 H2: ``project_root`` is the read root the handlers must be
    confined to (the service root: sandbox during acceptance/drill,
    real project root in normal runs). It is passed to the worker
    child as the single explicit env entry XG_PROJECT_READ_ROOT,
    which the handler modules read at import. ``None`` keeps the
    historical default (handlers fall back to the real root). The
    value always comes from the constructing side, never from tool
    arguments or the ambient environment.
    """

    def __init__(self, project_root: str | Path | None = None) -> None:
        self._entry = Path(__file__).with_name("_readonly_worker_entry.py")
        self.project_root = (
            Path(project_root) if project_root is not None else None)

    def execute(self, handler_id: str, arguments: dict[str, Any], *,
                timeout_seconds: int, max_output_chars: int) -> WorkerResult:
        if handler_id not in STATIC_HANDLER_REGISTRY:
            raise WorkerError("handler is not in the static registry")
        env = {k: os.environ[k] for k in
               ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP") if k in os.environ}
        # R8 H2: explicit read-root binding from the constructor.
        # Deliberately NOT inherited from os.environ: an ambient
        # XG_PROJECT_READ_ROOT must not redirect a gateway that was
        # built without a project_root, and a sandbox gateway must
        # not be redirected back to the real root by the ambient env.
        if self.project_root is not None:
            env["XG_PROJECT_READ_ROOT"] = str(self.project_root)
        # Explicit web.fetch enable flag only; no credentials pass through.
        if os.environ.get("XG_ENABLE_WEB_FETCH") == "1":
            env["XG_ENABLE_WEB_FETCH"] = "1"
        if os.environ.get("XG_ENABLE_CODE_SANDBOX") == "1":
            env["XG_ENABLE_CODE_SANDBOX"] = "1"
        try:
            proc = subprocess.run(
                [sys.executable, str(self._entry), handler_id,
                 str(max_output_chars)],
                input=json.dumps({"arguments": arguments},
                                 ensure_ascii=False).encode("utf-8") + b"\n",
                capture_output=True, timeout=timeout_seconds, env=env)
        except subprocess.TimeoutExpired:
            raise WorkerTimeoutError("read-only worker timed out") from None
        try:
            payload = json.loads(proc.stdout.decode("utf-8").strip())
        except (ValueError, UnicodeDecodeError):
            raise WorkerError("read-only worker returned invalid output") from None
        if not isinstance(payload, dict) \
                or payload.get("status") not in ("success", "failed") \
                or not isinstance(payload.get("output"), str) \
                or len(payload["output"]) > max_output_chars:
            raise WorkerError("read-only worker returned invalid output")
        return WorkerResult(output=payload["output"], duration_seconds=0.0, status=payload["status"])


_OKX_HANDLERS = {
    "okx.query": HandlerRef("xg_platform.okx_readonly", "okx_readonly_query"),
}
_OKX_SPECS = (
    ToolSpec("okx.query",
             "OKX read-only query (allowlisted GET endpoints only; "
             "transport disabled by default)",
             OKX_CAPABILITY, "read_only",
             {"endpoint": "string", "instId": "string",
              "instType": "string", "ccy": "string"},
             max_output_chars=64_000, timeout_seconds=10),
)


_PAPER_HANDLERS = {
    "paper.trade": HandlerRef("xg_platform.paper_trading", "paper_trade"),
}
_PAPER_SPECS = (
    ToolSpec("paper.trade",
             "Paper trading simulation (local virtual account, simulated "
             "fills only; no real exchange order path)",
             PAPER_CAPABILITY, "simulated",
             {"action": "string", "account": "string", "symbol": "string",
              "side": "string", "order_type": "string", "qty": "string",
              "price": "string", "limit_price": "string",
              "leverage": "string", "reduce_only": "boolean",
              "fast": "string", "slow": "string", "candles": "string",
              "seed": "string"},
             max_output_chars=64_000, timeout_seconds=30),
)


_WEB_HANDLERS = {
    "web.fetch": HandlerRef("xg_platform.web_fetch", "web_fetch"),
}
_WEB_SPECS = (
    ToolSpec("web.fetch",
             "Fetch an allowlisted public web page as text (HTTPS GET "
             "only, SSRF-protected; transport disabled by default)",
             WEB_CAPABILITY, "read_only", {"url": "string"},
             max_output_chars=64_000, timeout_seconds=20),
)


_SANDBOX_HANDLERS = {
    "code.run": HandlerRef("xg_platform.code_sandbox", "code_run"),
    "test.run": HandlerRef("xg_platform.code_sandbox", "test_run"),
}
_SANDBOX_SPECS = (
    ToolSpec("code.run",
             "Run a Python snippet in an isolated sandbox (AST "
             "allowlist, no network/files, timeout; disabled by default)",
             CODE_CAPABILITY, "sandboxed",
             {"code": "string", "timeout_seconds": "integer"},
             max_output_chars=16_000, timeout_seconds=15),
    ToolSpec("test.run",
             "Run one allowlisted project test file (tests/test_*.py) "
             "with bounded timeout; disabled by default",
             TEST_CAPABILITY, "sandboxed",
             {"path": "string", "timeout_seconds": "integer"},
             max_output_chars=16_000, timeout_seconds=30),
)


# ------------------------------------------------------- handler binding
# tool_id/capability/risk <-> handler binding (security audit A).
# A handler's danger is a property of the handler, not of the label a
# registration puts on it: execute_approved_write / code_run /
# test_run / paper_trade / web_fetch / okx_readonly_query must never
# be reachable under a read_only risk or a mismatched capability, and
# no built-in tool may be silently re-pointed at a different handler.
_BUILTIN_HANDLERS = {}
for _table in (_PROJECT_HANDLERS, _WRITE_HANDLERS, _OKX_HANDLERS,
               _PAPER_HANDLERS, _WEB_HANDLERS, _SANDBOX_HANDLERS):
    _BUILTIN_HANDLERS.update(_table)
_BUILTIN_SPECS = {
    spec.tool_id: spec
    for spec in (_PROJECT_SPECS + _WRITE_SPECS + _OKX_SPECS
                 + _PAPER_SPECS + _WEB_SPECS + _SANDBOX_SPECS)
}
# handler_id -> the exact (tool_id, capability, risk) it may serve.
_HANDLER_BINDINGS = {
    f"{ref.module}:{ref.function}": (
        tool_id, _TOOL_CAPABILITIES[tool_id], _TOOL_RISKS[tool_id])
    for tool_id, ref in _BUILTIN_HANDLERS.items()
}
# Handlers that mutate / execute / reach the network or an exchange.
# They may only ever serve their one bound built-in tool above.
_DANGEROUS_HANDLER_IDS = frozenset({
    "xg_platform.write_approval:execute_approved_write",
    "xg_platform.code_sandbox:code_run",
    "xg_platform.code_sandbox:test_run",
    "xg_platform.paper_trading:paper_trade",
    "xg_platform.web_fetch:web_fetch",
    "xg_platform.okx_readonly:okx_readonly_query",
})
# Plugin tools may bind ONLY to the reviewed plugin handler registry
# (plugins.BUILTIN_PLUGIN_HANDLERS), with that handler's exact
# capability and input schema, at read_only risk. Every other static
# handler -- dangerous or merely built-in -- is refused for plugins,
# so a plugin cannot disguise a write/exec/trade handler as a benign
# text tool, nor borrow a built-in read handler under a new name.
_PLUGIN_HANDLER_BINDINGS = {
    f"{builtin.ref.module}:{builtin.ref.function}": builtin
    for builtin in BUILTIN_PLUGIN_HANDLERS.values()
}


def _handler_id(ref: HandlerRef) -> str:
    return f"{ref.module}:{ref.function}"


def _validate_builtin_binding(spec: ToolSpec, ref: HandlerRef) -> None:
    """A built-in tool must keep its exact spec + handler pairing."""
    expected_spec = _BUILTIN_SPECS.get(spec.tool_id)
    expected_ref = _BUILTIN_HANDLERS.get(spec.tool_id)
    if expected_spec is None or expected_ref is None:
        raise ValueError(f"unknown built-in tool {spec.tool_id}")
    if (spec.capability, spec.risk) != (
            expected_spec.capability, expected_spec.risk) \
            or dict(spec.input_schema) != dict(expected_spec.input_schema):
        raise ValueError(
            f"built-in tool {spec.tool_id} capability/risk/schema "
            "does not match its binding")
    if ref != expected_ref:
        raise ValueError(
            f"built-in tool {spec.tool_id} handler {_handler_id(ref)} "
            "does not match its bound handler "
            f"{_handler_id(expected_ref)}; disguised registration refused")


def _validate_plugin_binding(spec: ToolSpec, ref: HandlerRef) -> None:
    handler_id = _handler_id(ref)
    if handler_id in _DANGEROUS_HANDLER_IDS:
        raise ValueError(
            f"plugin tool {spec.tool_id} handler {handler_id} is a "
            "dangerous handler and may not be registered as a plugin "
            "tool at any risk/capability")
    builtin = _PLUGIN_HANDLER_BINDINGS.get(handler_id)
    if builtin is None:
        raise ValueError(
            f"plugin tool {spec.tool_id} handler {handler_id} is not "
            "a reviewed plugin handler; built-in handlers may not be "
            "re-registered under a plugin tool id")
    if spec.risk != "read_only" or spec.capability != builtin.capability:
        raise ValueError(
            f"plugin tool {spec.tool_id} risk/capability does not "
            f"match handler {handler_id} binding "
            f"({builtin.capability}/read_only)")
    if dict(spec.input_schema) != dict(builtin.input_schema):
        raise ValueError(
            f"plugin tool {spec.tool_id} input_schema does not match "
            f"handler {handler_id} binding")


def _validated_plugin_registrations(plugin_tools) -> dict:
    """插件工具注册二次校验：只读+能力白名单+非内置命名空间+handler 绑定。

    清单层（plugins.parse_plugin）已校验一遍；这里在注册进网关/
    闭环前再验，任何越界直接拒绝构造（fail-closed）。handler 绑定
    是关键一层：危险 handler（写审批/代码执行/模拟交易/网页抓取/
    OKX）配 read_only 风险或不匹配 capability 的伪装注册一律拒绝。
    """
    registrations: dict[str, tuple[ToolSpec, HandlerRef]] = {}
    for spec, ref in plugin_tools or ():
        if not isinstance(spec, ToolSpec) \
                or not isinstance(ref, HandlerRef):
            raise ValueError("plugin tools must be (ToolSpec, HandlerRef)")
        if spec.risk != "read_only" \
                or spec.capability not in ALLOWED_PLUGIN_CAPABILITIES:
            raise ValueError(
                f"plugin tool {spec.tool_id} risk/capability denied")
        if spec.tool_id in _TOOL_CAPABILITIES \
                or spec.tool_id.startswith(RESERVED_TOOL_PREFIXES):
            raise ValueError(
                f"plugin tool {spec.tool_id} collides with built-ins")
        if _handler_id(ref) not in STATIC_HANDLER_REGISTRY:
            raise ValueError(
                f"plugin tool {spec.tool_id} handler is not in the "
                "static trusted registry")
        _validate_plugin_binding(spec, ref)
        if spec.tool_id in registrations:
            raise ValueError(f"duplicate plugin tool {spec.tool_id}")
        registrations[spec.tool_id] = (spec, ref)
    return registrations


def create_offline_readonly_tool_gateway(
        *, audit_database: str | Path, agents: dict[str, Agent],
        project_root: str | Path | None = None,
        enable_okx_readonly: bool = False,
        enable_paper_trading: bool = False,
        enable_write_approval: bool = False,
        enable_web_fetch: bool = False,
        enable_code_sandbox: bool = False,
        plugin_tools=()) -> ToolGateway:
    """OKX/paper/write/web/sandbox tools register only when enabled.

    plugin_tools 只应传入已显式启用插件的工具注册表
    （plugins.plugin_tool_registrations）；禁用插件的工具不注册。

    project_root 是工具读根（R8 H2）：对话服务传 self.root，
    验收/演练沙箱里即沙箱根，工具只能读沙箱、读不到真实 data/；
    正常运行 root=真实根，行为不变。None 保持旧默认（真实根）。
    import_root 仍是代码根（worker 导入 handler 代码用），与
    读根是两回事，不得指向沙箱占位源码树。
    """
    code_root = Path(__file__).resolve().parents[2]
    specs = _PROJECT_SPECS + (_OKX_SPECS if enable_okx_readonly else ()) \
        + (_PAPER_SPECS if enable_paper_trading else ()) \
        + (_WRITE_SPECS if enable_write_approval else ()) \
        + (_WEB_SPECS if enable_web_fetch else ()) \
        + (_SANDBOX_SPECS if enable_code_sandbox else ())
    handlers = dict(_PROJECT_HANDLERS)
    if enable_okx_readonly:
        handlers.update(_OKX_HANDLERS)
    if enable_paper_trading:
        handlers.update(_PAPER_HANDLERS)
    if enable_write_approval:
        handlers.update(_WRITE_HANDLERS)
    if enable_web_fetch:
        handlers.update(_WEB_HANDLERS)
    if enable_code_sandbox:
        handlers.update(_SANDBOX_HANDLERS)
    plugin_registrations = _validated_plugin_registrations(plugin_tools)
    # Every assembled built-in pairing must match its binding exactly;
    # a tampered table or future edit that re-points a tool at a
    # dangerous handler fails construction instead of executing.
    for spec in specs:
        _validate_builtin_binding(spec, handlers[spec.tool_id])
    specs = specs + tuple(
        spec for spec, _ref in plugin_registrations.values())
    handlers.update({
        tool_id: ref
        for tool_id, (_spec, ref) in plugin_registrations.items()})
    return ToolGateway(
        specs, handlers, audit_database,
        agents=agents, import_root=code_root,
        worker_executor=SubprocessReadOnlyExecutor(
            project_root=project_root))


@dataclass(frozen=True)
class ReadOnlyLoopResult:
    task_id: str
    agent_id: str
    status: str            # completed | blocked_* | denied | failed
    summary: str
    tool_id: str | None
    tool_status: str | None
    output: str
    audit_id: str | None
    model_text: str | None
    simulated_charge_usd: str | None
    execution_started: bool  # True only for the read-only tool execution


class ReadOnlyAgentLoop:
    """Composes AgentRuntime + OfflineModelGateway + ToolGateway, read-only."""

    def __init__(self, *, agent_runtime: AgentRuntime,
                 tool_gateway: ToolGateway,
                 model_gateway: OfflineModelGateway | None = None,
                 enable_okx_readonly: bool = False,
                 enable_paper_trading: bool = False,
                 enable_write_approval: bool = False,
                 enable_web_fetch: bool = False,
                 enable_code_sandbox: bool = False,
                 plugin_tools=(), plugin_usage_store=None,
                 plugin_tool_owners=None):
        self.agent_runtime = agent_runtime
        self.tool_gateway = tool_gateway
        self.model_gateway = model_gateway
        # 插件工具：仅已显式启用插件的注册表进入闭环 allowlist；
        # 禁用插件的工具不在此表，调用直接 blocked（不发票据）。
        self._plugin_registrations = \
            _validated_plugin_registrations(plugin_tools)
        self._plugin_capabilities = {
            tool_id: spec.capability
            for tool_id, (spec, _ref) in
            self._plugin_registrations.items()}
        # 插件沙箱资源配额：用量存储 + 工具→插件归属；归属必须是
        # 已注册插件工具子集，伪造归属拒绝构造。未注入则不计量
        # （对话入口默认注入，见 agent_chat）。
        self._plugin_usage_store = plugin_usage_store
        owners = dict(plugin_tool_owners or {})
        if not set(owners) <= set(self._plugin_registrations) or any(
                not isinstance(name, str) or not name
                for name in owners.values()):
            raise ValueError("plugin tool owners must map registered "
                             "plugin tools to plugin names")
        self._plugin_tool_owners = owners
        # OKX capability is opt-in at both layers: gateway registration
        # and this loop flag; the connector transport stays disabled
        # until a further explicit decision.
        self.enable_okx_readonly = enable_okx_readonly is True
        self.enable_paper_trading = enable_paper_trading is True
        # Writes need three gates: this flag, gateway registration, and a
        # human-approved unexpired queue request checked by the handler.
        self.enable_write_approval = enable_write_approval is True
        # Web fetch needs this flag + gateway registration + handler
        # transport enable (env/config); default all off.
        self.enable_web_fetch = enable_web_fetch is True
        # Code sandbox needs this flag + gateway registration + handler
        # enable (env/config); default all off.
        self.enable_code_sandbox = enable_code_sandbox is True

    def run(self, *, agent_id: str, task_id: str, goal: str, tool_id: str,
            arguments: dict[str, Any],
            model_fixture: GatewayTestFixture | None = None) -> ReadOnlyLoopResult:
        def blocked(status: str, summary: str) -> ReadOnlyLoopResult:
            return ReadOnlyLoopResult(
                task_id=task_id, agent_id=agent_id, status=status,
                summary=summary, tool_id=tool_id, tool_status=None, output="",
                audit_id=None, model_text=None, simulated_charge_usd=None,
                execution_started=False)

        # 1) Allowlist first: writes / unknown tools never reach a ticket.
        #    插件工具仅在插件显式启用并注册后才在 allowlist 内。
        if tool_id not in _TOOL_CAPABILITIES \
                and tool_id not in self._plugin_capabilities:
            return blocked("blocked_tool_not_allowlisted",
                           "工具不在只读 allowlist 内，已拒绝（写操作保持 fail-closed；插件工具需先显式启用插件）。")
        if tool_id in OKX_TOOL_IDS and not self.enable_okx_readonly:
            return blocked("blocked_okx_not_enabled",
                           "okx.readonly 默认禁用，需显式开启后才能查询。")
        if tool_id in PAPER_TOOL_IDS and not self.enable_paper_trading:
            return blocked("blocked_paper_not_enabled",
                           "paper.trade 默认禁用，需显式开启后才能模拟交易。")
        if tool_id in WEB_TOOL_IDS and not self.enable_web_fetch:
            return blocked("blocked_web_not_enabled",
                           "web.fetch 默认禁用，需显式开启后才能抓取网页。")
        if tool_id in SANDBOX_TOOL_IDS and not self.enable_code_sandbox:
            return blocked("blocked_sandbox_not_enabled",
                           "code.run/test.run 默认禁用，需显式开启沙箱。")
        if tool_id in WRITE_TOOL_IDS and not self.enable_write_approval:
            return blocked("blocked_write_not_enabled",
                           "project.write_text 默认禁用；启用后仍需人工审批批准。")
        capability = _TOOL_CAPABILITIES.get(tool_id) \
            or self._plugin_capabilities[tool_id]
        expected_risk = _TOOL_RISKS.get(tool_id, "read_only")
        spec = self.tool_gateway.specs.get(tool_id)
        if spec is None or spec.risk != expected_risk \
                or spec.capability != capability:
            return blocked("blocked_tool_not_readonly",
                           f"工具规格与 {capability} 不符，已拒绝。")
        # Handler binding re-checked at run time: a gateway assembled
        # elsewhere (bypassing create_offline_readonly_tool_gateway)
        # must not be able to point a benign-looking tool_id/spec at
        # a dangerous handler. The handler in the gateway has to be
        # exactly the bound handler for this tool_id.
        gateway_handlers = getattr(self.tool_gateway, "handlers", None)
        actual_ref = gateway_handlers.get(tool_id) \
            if gateway_handlers is not None else None
        if tool_id in self._plugin_registrations:
            expected_ref = self._plugin_registrations[tool_id][1]
            binding_ok = actual_ref == expected_ref
            if binding_ok:
                try:
                    _validate_plugin_binding(spec, actual_ref)
                except ValueError:
                    binding_ok = False
        else:
            expected_ref = _BUILTIN_HANDLERS.get(tool_id)
            binding_ok = actual_ref is not None \
                and actual_ref == expected_ref
        if not binding_ok:
            return blocked(
                "blocked_tool_not_readonly",
                f"工具 {tool_id} 的 handler 绑定与规格不符"
                "（伪装注册），已拒绝。")

        # 2) AgentRuntime permission + planning gate (tool capability).
        plan = self.agent_runtime.dispatch(
            agent_id, task_id=task_id, goal=goal, capability=capability)
        if plan.status != "planned_only":
            return blocked(plan.status, plan.summary)

        # 3) Mock model planning assistance via cost-gated gateway.
        #    Model output is advisory only and cannot authorize execution.
        model_text = None
        charge = None
        if self.model_gateway is not None:
            if model_fixture is None:
                return blocked("blocked_model_fixture_missing",
                               "离线模型网关需要显式 token fixture，已拒绝。")
            try:
                gateway_result = self.model_gateway.generate(
                    f"为只读任务生成规划提示，不要执行动作。目标：{goal.strip()}；"
                    f"工具：{tool_id}；参数键：{sorted(arguments)}",
                    max_input_tokens=model_fixture.max_input_tokens,
                    max_output_tokens=model_fixture.max_output_tokens,
                    simulated_usage=model_fixture.simulated_usage,
                    system_prompt="模型输出仅供参考，不构成授权。",
                )
            except Exception as exc:  # budget/quota/provider: fail-closed
                return blocked("blocked_model_gateway",
                               f"模型网关拒绝（{type(exc).__name__}），未执行工具。")
            model_text = gateway_result.response.text
            charge = str(gateway_result.charged_usd)

        if tool_id in PAPER_TOOL_IDS or tool_id in SANDBOX_TOOL_IDS \
                or tool_id == "data.analyze" \
                or tool_id in self._plugin_capabilities:
            # Gateway requires exact-schema arguments; fill neutral
            # defaults for omitted optional paper fields.
            defaults = {"string": "", "integer": 0, "boolean": False}
            arguments = {key: arguments.get(key, defaults[kind])
                         for key, kind in spec.input_schema.items()}

        # 3.5) 插件配额预检：超限/用量文件损坏 fail-closed，
        # 在发票据前拦截，不执行工具。
        plugin_owner = self._plugin_tool_owners.get(tool_id)
        if plugin_owner and self._plugin_usage_store is not None:
            try:
                allowed, reason = self._plugin_usage_store.check(
                    plugin_owner)
            except PluginError:
                return blocked(
                    "blocked_plugin_quota",
                    "插件用量统计不可用（fail-closed），已拒绝执行。")
            if not allowed:
                return blocked("blocked_plugin_quota", reason + "，已拒绝执行。")

        # 4) One-use approval ticket + audited isolated execution.
        try:
            ticket = self.tool_gateway.issue_approval(
                agent_id=agent_id, tool_id=tool_id, arguments=arguments)
            result = self.tool_gateway.invoke(
                ticket, agent_id=agent_id, arguments=arguments)
        except ToolDeniedError:
            return ReadOnlyLoopResult(
                task_id=task_id, agent_id=agent_id, status="denied",
                summary="工具授权被拒绝，未执行。", tool_id=tool_id,
                tool_status=None, output="", audit_id=None,
                model_text=model_text, simulated_charge_usd=charge,
                execution_started=False)
        status = "completed" if result.status == "success" else "failed"
        summary = plan.summary
        if plugin_owner and self._plugin_usage_store is not None:
            try:
                self._plugin_usage_store.record(
                    plugin_owner, tool_id,
                    output_chars=len(result.output or ""),
                    success=result.status == "success")
            except PluginError:
                summary += "（插件用量记录失败，下次调用将 fail-closed）"
        return ReadOnlyLoopResult(
            task_id=task_id, agent_id=agent_id, status=status,
            summary=summary, tool_id=tool_id, tool_status=result.status,
            output=result.output, audit_id=result.audit_id,
            model_text=model_text, simulated_charge_usd=charge,
            execution_started=True)
