"""插件与扩展机制：本地 JSON 清单声明只读工具（全离线，fail-closed）。

插件 = plugins/*.json 清单（名称/版本/工具定义/能力需求）。安全
边界（不降低既有门槛）：
- 能力白名单：插件只能声明只读/规划类能力，write/trading/电脑
  操作/外部能力一律在加载时拒绝，坏清单整体拒绝不静默跳过。
- 风险等级：插件工具只能是 read_only，simulated/write_approved/
  sandboxed 等更高风险一律拒绝（那些风险级在网关层另有硬限制）。
- 处理器必须是平台内置受信注册表（BUILTIN_PLUGIN_HANDLERS）中的
  键，清单不能声明任意模块/函数路径——插件扩展工具定义，不扩
  代码执行面；新增处理器须经代码审查进仓库并登记注册表。
- 工具 ID 不能占用内置命名空间（project./okx./paper. 等），防伪装。
- 默认禁用：启用状态持久化在 data/plugin_state.json，须显式
  enable；只有启用插件的工具才注册进 ToolGateway/只读闭环，
  执行仍走同一一次性票据+审计哈希链+隔离子进程。
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any

from .isolated_worker import HandlerRef
from .tool_gateway import ToolSpec

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PLUGINS_DIR = ROOT / "plugins"
STATE_FILENAME = "plugin_state.json"
MAX_PLUGIN_BYTES = 64 * 1024
MAX_PLUGIN_FILES = 64
MAX_STATE_BYTES = 64 * 1024
MAX_ENABLED_ENTRIES = 256
MAX_TOOLS_PER_PLUGIN = 8
MAX_OUTPUT_CHARS = 20_000
MAX_TIMEOUT_SECONDS = 10

# 插件可声明的能力白名单：只读与规划类。写/交易/电脑/外部能力
# （project.write、paper.trade、okx.*、computer.*、web.read、
# code.run 等）不在名单内，声明即拒绝。
ALLOWED_PLUGIN_CAPABILITIES = frozenset({
    "project.read", "memory.read", "task.summarize", "text.process",
})
# 插件工具唯一允许的风险等级。
ALLOWED_PLUGIN_RISK = "read_only"
# 内置工具命名空间：插件工具 ID 禁止占用，防伪装内置工具。
RESERVED_TOOL_PREFIXES = (
    "project.", "okx.", "paper.", "web.", "code.", "test.",
    "doc.", "data.", "report.", "skill:", "plugin.",
)
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{2,63}")
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")
_TOOL_ID_RE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+")
_FIELD_RE = re.compile(r"[a-z][a-z0-9_]*")
_SCHEMA_TYPES = frozenset({"string", "integer", "boolean"})
_PLUGIN_FIELDS = frozenset({
    "name", "title", "version", "description", "capabilities", "tools"})
_TOOL_FIELDS = frozenset({
    "tool_id", "description", "capability", "risk", "handler",
    "input_schema", "max_output_chars", "timeout_seconds"})


class PluginError(ValueError):
    """插件清单/状态不合法（fail-closed，不降级执行）。"""


@dataclass(frozen=True)
class BuiltinHandler:
    """内置受信处理器登记：引用 + 固定 schema + 固定能力。"""
    ref: HandlerRef
    input_schema: dict[str, str]
    capability: str


# 内置受信处理器注册表：清单 handler 键只能取自这里，且工具的
# input_schema/capability 必须与登记完全一致，防清单错配参数面。
BUILTIN_PLUGIN_HANDLERS: MappingProxyType = MappingProxyType({
    "text.word_count": BuiltinHandler(
        HandlerRef("xg_platform.plugin_text_tools", "word_count"),
        {"text": "string"}, "text.process"),
    "text.keywords": BuiltinHandler(
        HandlerRef("xg_platform.plugin_text_tools", "keywords"),
        {"text": "string", "limit": "integer"}, "text.process"),
})


@dataclass(frozen=True)
class PluginTool:
    tool_id: str
    description: str
    capability: str
    risk: str
    handler: str
    input_schema: dict[str, str] = field(default_factory=dict)
    max_output_chars: int = MAX_OUTPUT_CHARS
    timeout_seconds: int = MAX_TIMEOUT_SECONDS

    def to_spec(self) -> ToolSpec:
        return ToolSpec(
            self.tool_id, self.description, self.capability, self.risk,
            dict(self.input_schema),
            max_output_chars=self.max_output_chars,
            timeout_seconds=self.timeout_seconds)

    def handler_ref(self) -> HandlerRef:
        return BUILTIN_PLUGIN_HANDLERS[self.handler].ref

    def to_dict(self) -> dict:
        return {
            "tool_id": self.tool_id, "description": self.description,
            "capability": self.capability, "risk": self.risk,
            "handler": self.handler,
            "input_schema": dict(self.input_schema),
            "max_output_chars": self.max_output_chars,
            "timeout_seconds": self.timeout_seconds,
        }


@dataclass(frozen=True)
class Plugin:
    name: str
    title: str
    version: str
    description: str
    capabilities: tuple[str, ...]
    tools: tuple[PluginTool, ...]
    source: str = ""

    def to_dict(self, *, enabled: bool | None = None) -> dict:
        data = {
            "name": self.name, "title": self.title,
            "version": self.version, "description": self.description,
            "capabilities": list(self.capabilities),
            "tools": [tool.to_dict() for tool in self.tools],
            "source": self.source,
        }
        if enabled is not None:
            data["enabled"] = enabled
        return data


def _require_str(data: dict, key: str, *, max_len: int = 500) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() \
            or len(value) > max_len:
        raise PluginError(f"plugin field {key!r} must be non-empty text")
    return value.strip()


def _parse_tool(raw: Any, *, plugin_name: str,
                capabilities: tuple[str, ...]) -> PluginTool:
    if not isinstance(raw, dict):
        raise PluginError(f"plugin {plugin_name} tool must be an object")
    unknown = set(raw) - _TOOL_FIELDS
    if unknown:
        raise PluginError(
            f"plugin {plugin_name} tool has unknown fields: "
            f"{sorted(unknown)}")
    tool_id = _require_str(raw, "tool_id", max_len=80)
    if not _TOOL_ID_RE.fullmatch(tool_id):
        raise PluginError(
            f"plugin {plugin_name} invalid tool_id {tool_id!r}")
    if tool_id.startswith(RESERVED_TOOL_PREFIXES):
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id!r} uses a reserved "
            "built-in namespace")
    description = _require_str(raw, "description")
    capability = _require_str(raw, "capability", max_len=64)
    if capability not in ALLOWED_PLUGIN_CAPABILITIES:
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id} declares denied "
            f"capability {capability!r} "
            "(write/trading/external never allowed)")
    if capability not in capabilities:
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id} capability "
            f"{capability!r} not declared in plugin capabilities")
    risk = raw.get("risk", ALLOWED_PLUGIN_RISK)
    if risk != ALLOWED_PLUGIN_RISK:
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id} risk {risk!r} "
            f"denied: plugin tools must be {ALLOWED_PLUGIN_RISK}")
    handler = _require_str(raw, "handler", max_len=80)
    builtin = BUILTIN_PLUGIN_HANDLERS.get(handler)
    if builtin is None:
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id} handler "
            f"{handler!r} is not a built-in trusted handler")
    schema = raw.get("input_schema")
    if not isinstance(schema, dict) or len(schema) > 8 or any(
            not isinstance(k, str) or not _FIELD_RE.fullmatch(k)
            or v not in _SCHEMA_TYPES for k, v in schema.items()):
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id} input_schema invalid")
    if dict(schema) != builtin.input_schema:
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id} input_schema must "
            f"match built-in handler {handler!r} exactly")
    if capability != builtin.capability:
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id} capability must be "
            f"{builtin.capability!r} for handler {handler!r}")
    max_output = raw.get("max_output_chars", MAX_OUTPUT_CHARS)
    if type(max_output) is not int \
            or not 1 <= max_output <= MAX_OUTPUT_CHARS:
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id} "
            "max_output_chars out of bounds")
    timeout = raw.get("timeout_seconds", MAX_TIMEOUT_SECONDS)
    if type(timeout) is not int \
            or not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
        raise PluginError(
            f"plugin {plugin_name} tool {tool_id} "
            "timeout_seconds out of bounds")
    return PluginTool(tool_id, description, capability, risk, handler,
                      dict(schema), max_output, timeout)


def parse_plugin(data: Any, *, source: str = "") -> Plugin:
    """校验并构造插件；任何越界声明直接拒绝（不降级执行）。"""
    if not isinstance(data, dict):
        raise PluginError("plugin manifest must be a JSON object")
    unknown = set(data) - _PLUGIN_FIELDS
    if unknown:
        raise PluginError(
            f"plugin manifest has unknown fields: {sorted(unknown)}")
    name = _require_str(data, "name", max_len=64)
    if not _NAME_RE.fullmatch(name):
        raise PluginError(f"invalid plugin name {name!r}")
    title = _require_str(data, "title", max_len=80)
    version = _require_str(data, "version", max_len=32)
    if not _VERSION_RE.fullmatch(version):
        raise PluginError(
            f"plugin {name} version must be MAJOR.MINOR.PATCH")
    description = _require_str(data, "description")
    raw_caps = data.get("capabilities")
    if not isinstance(raw_caps, list) or not raw_caps \
            or len(raw_caps) > 8 or any(
                not isinstance(c, str) or not c.strip()
                for c in raw_caps):
        raise PluginError(f"plugin {name} capabilities invalid")
    capabilities = tuple(c.strip() for c in raw_caps)
    if len(set(capabilities)) != len(capabilities):
        raise PluginError(f"plugin {name} capabilities duplicated")
    denied = set(capabilities) - ALLOWED_PLUGIN_CAPABILITIES
    if denied:
        raise PluginError(
            f"plugin {name} declares denied capabilities: "
            f"{sorted(denied)} (write/trading/external never allowed)")
    raw_tools = data.get("tools")
    if not isinstance(raw_tools, list) or not raw_tools \
            or len(raw_tools) > MAX_TOOLS_PER_PLUGIN:
        raise PluginError(
            f"plugin {name} tools must be 1..{MAX_TOOLS_PER_PLUGIN}")
    tools = tuple(_parse_tool(raw, plugin_name=name,
                              capabilities=capabilities)
                  for raw in raw_tools)
    tool_ids = [tool.tool_id for tool in tools]
    if len(set(tool_ids)) != len(tool_ids):
        raise PluginError(f"plugin {name} duplicate tool IDs")
    return Plugin(name, title, version, description, capabilities,
                  tools, source)


def load_plugins(plugins_dir: Path | None = None) -> dict[str, Plugin]:
    """加载目录下全部 *.json 清单；坏清单整体拒绝，不静默跳过。"""
    directory = Path(plugins_dir) if plugins_dir else DEFAULT_PLUGINS_DIR
    plugins: dict[str, Plugin] = {}
    tool_owners: dict[str, str] = {}
    if not directory.is_dir():
        return plugins
    paths = sorted(directory.glob("*.json"))
    if len(paths) > MAX_PLUGIN_FILES:
        raise PluginError(
            f"too many plugin files (>{MAX_PLUGIN_FILES})")
    for path in paths:
        if path.name.startswith(".") or path.is_symlink():
            raise PluginError(f"plugin file refused: {path.name}")
        if path.stat().st_size > MAX_PLUGIN_BYTES:
            raise PluginError(f"plugin file too large: {path.name}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError,
                RecursionError) as exc:
            raise PluginError(
                f"plugin file unreadable: {path.name}") from exc
        plugin = parse_plugin(data, source=path.name)
        if plugin.name in plugins:
            raise PluginError(f"duplicate plugin name {plugin.name}")
        for tool in plugin.tools:
            if tool.tool_id in tool_owners:
                raise PluginError(
                    f"tool {tool.tool_id} declared by both "
                    f"{tool_owners[tool.tool_id]} and {plugin.name}")
            tool_owners[tool.tool_id] = plugin.name
        plugins[plugin.name] = plugin
    return plugins


# ------------------------------------------------------------ 启用状态
def _state_path(data_dir: Path) -> Path:
    return Path(data_dir) / STATE_FILENAME


def load_enabled(data_dir: Path) -> frozenset[str]:
    """读启用集合；状态文件缺失=全部禁用，损坏=fail-closed 报错。"""
    path = _state_path(data_dir)
    if not path.exists():
        return frozenset()
    try:
        if path.stat().st_size > MAX_STATE_BYTES:
            raise PluginError("plugin state file too large")
        data = json.loads(path.read_text(encoding="utf-8"))
    except PluginError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError,
            RecursionError) as exc:
        raise PluginError("plugin state file unreadable") from exc
    enabled = data.get("enabled") if isinstance(data, dict) else None
    if not isinstance(enabled, list) \
            or len(enabled) > MAX_ENABLED_ENTRIES or any(
                not isinstance(item, str)
                or not _NAME_RE.fullmatch(item)
                for item in enabled):
        raise PluginError("plugin state file invalid")
    return frozenset(enabled)


def _save_enabled(data_dir: Path, enabled: frozenset[str]) -> None:
    path = _state_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "enabled": sorted(enabled),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def set_plugin_enabled(name: str, enabled: bool, *,
                       plugins_dir: Path | None = None,
                       data_dir: Path) -> Plugin:
    """显式启用/禁用插件并持久化；未知插件拒绝。"""
    plugins = load_plugins(plugins_dir)
    plugin = plugins.get(name)
    if plugin is None:
        raise PluginError(f"unknown plugin {name!r}")
    current = set(load_enabled(data_dir))
    if enabled:
        current.add(name)
    else:
        current.discard(name)
    _save_enabled(data_dir, frozenset(current))
    return plugin


def enabled_plugins(plugins_dir: Path | None = None, *,
                    data_dir: Path) -> tuple[Plugin, ...]:
    """已启用插件（清单校验通过且状态显式启用）；其余不可用。"""
    plugins = load_plugins(plugins_dir)
    enabled = load_enabled(data_dir)
    return tuple(plugins[name] for name in sorted(enabled)
                 if name in plugins)


def plugin_tool_registrations(
        plugins: tuple[Plugin, ...]) -> tuple[tuple[ToolSpec, HandlerRef], ...]:
    """启用插件的工具注册表（规格+受信处理器），供网关/闭环注入。"""
    registrations = []
    seen: set[str] = set()
    for plugin in plugins:
        for tool in plugin.tools:
            if tool.tool_id in seen:
                raise PluginError(f"duplicate plugin tool {tool.tool_id}")
            seen.add(tool.tool_id)
            registrations.append((tool.to_spec(), tool.handler_ref()))
    return tuple(registrations)


def collect_plugins(plugins_dir: Path | None = None, *,
                    data_dir: Path) -> dict:
    """仪表盘/CLI 用聚合；清单或状态损坏降级为 error，不崩溃。"""
    try:
        plugins = load_plugins(plugins_dir)
        enabled = load_enabled(data_dir)
    except PluginError as exc:
        return {"plugins": [], "enabled_count": 0,
                "error": type(exc).__name__, "detail": str(exc)[:200]}
    rows = [plugin.to_dict(enabled=plugin.name in enabled)
            for plugin in sorted(plugins.values(),
                                 key=lambda item: item.name)]
    return {"plugins": rows,
            "enabled_count": sum(1 for row in rows if row["enabled"]),
            "error": None}
