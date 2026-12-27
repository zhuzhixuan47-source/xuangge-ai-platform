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
import math
import os
import re
import threading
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
USAGE_FILENAME = "plugin_usage.json"
CATALOG_FILENAME = "catalog.json"
MAX_USAGE_BYTES = 256 * 1024
MAX_DEPENDENCIES = 8
# 插件沙箱资源配额默认值：单插件每日调用次数与输出字符上限，
# 超限在发票据前拦截（blocked_plugin_quota），不执行工具。
DEFAULT_MAX_CALLS_PER_DAY = 200
DEFAULT_MAX_OUTPUT_CHARS_PER_DAY = 1_000_000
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
# 控制字符（C0/DEL/C1）与双向文本覆盖字符：插件文本字段
# （title/description/category/工具描述等）一律拒绝，防终端/
# 日志欺骗（bidi trojan 类），与 skills/marketplace 同口径。
_BIDI_CHARS = frozenset(
    "\u202a\u202b\u202c\u202d\u202e"
    "\u2066\u2067\u2068\u2069\u200e\u200f\u061c\ufeff")


def _has_forbidden_text(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159
               or ch in _BIDI_CHARS for ch in value)


_TOOL_ID_RE = re.compile(r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+")
_FIELD_RE = re.compile(r"[a-z][a-z0-9_]*")
_SCHEMA_TYPES = frozenset({"string", "integer", "boolean"})
_PLUGIN_FIELDS = frozenset({
    "name", "title", "version", "description", "capabilities", "tools",
    "category", "rating", "dependencies"})
_DEPENDENCY_FIELDS = frozenset({"name", "min_version"})
_CATALOG_FIELDS = frozenset({"catalog_version", "plugins"})
_CATALOG_ENTRY_FIELDS = frozenset({
    "name", "title", "category", "version", "rating", "description",
    "tools", "dependencies", "builtin"})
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
    "format.convert": BuiltinHandler(
        HandlerRef("xg_platform.plugin_format_tools", "convert_format"),
        {"text": "string", "from_format": "string",
         "to_format": "string"}, "text.process"),
    "text.sentiment": BuiltinHandler(
        HandlerRef("xg_platform.plugin_text_analysis", "sentiment"),
        {"text": "string"}, "text.process"),
    "text.summarize": BuiltinHandler(
        HandlerRef("xg_platform.plugin_text_analysis", "summarize"),
        {"text": "string", "max_sentences": "integer"}, "text.process"),
    "math.evaluate": BuiltinHandler(
        HandlerRef("xg_platform.plugin_math_tools", "evaluate"),
        {"expression": "string"}, "text.process"),
    "math.statistics": BuiltinHandler(
        HandlerRef("xg_platform.plugin_math_tools", "statistics_tool"),
        {"text": "string"}, "text.process"),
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
class PluginDependency:
    """插件依赖声明：依赖插件名 + 可选最低版本。"""
    name: str
    min_version: str = ""

    def to_dict(self) -> dict:
        return {"name": self.name, "min_version": self.min_version}


@dataclass(frozen=True)
class Plugin:
    name: str
    title: str
    version: str
    description: str
    capabilities: tuple[str, ...]
    tools: tuple[PluginTool, ...]
    source: str = ""
    category: str = "通用"
    rating: float = 0.0
    dependencies: tuple[PluginDependency, ...] = ()

    def to_dict(self, *, enabled: bool | None = None) -> dict:
        data = {
            "name": self.name, "title": self.title,
            "version": self.version, "description": self.description,
            "category": self.category, "rating": self.rating,
            "dependencies": [dep.to_dict()
                             for dep in self.dependencies],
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
            or len(value) > max_len or _has_forbidden_text(value):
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
    category = data.get("category", "通用")
    if not isinstance(category, str) \
            or not 1 <= len(category.strip()) <= 40 \
            or _has_forbidden_text(category):
        raise PluginError(f"plugin {name} category invalid")
    rating = data.get("rating", 0.0)
    if isinstance(rating, bool) \
            or not isinstance(rating, (int, float)) \
            or not math.isfinite(rating) or not 0 <= rating <= 5:
        raise PluginError(f"plugin {name} rating must be 0..5")
    dependencies = _parse_dependencies(data.get("dependencies", []),
                                       plugin_name=name)
    return Plugin(name, title, version, description, capabilities,
                  tools, source, category.strip(), float(rating),
                  dependencies)


def _parse_dependencies(raw: Any, *, plugin_name: str
                        ) -> tuple[PluginDependency, ...]:
    if not isinstance(raw, list) or len(raw) > MAX_DEPENDENCIES:
        raise PluginError(f"plugin {plugin_name} dependencies invalid")
    dependencies = []
    seen = set()
    for entry in raw:
        if not isinstance(entry, dict) \
                or set(entry) - _DEPENDENCY_FIELDS \
                or "name" not in entry:
            raise PluginError(
                f"plugin {plugin_name} dependency entry invalid")
        dep_name = entry["name"]
        if not isinstance(dep_name, str) \
                or not _NAME_RE.fullmatch(dep_name):
            raise PluginError(
                f"plugin {plugin_name} dependency name invalid")
        if dep_name == plugin_name:
            raise PluginError(
                f"plugin {plugin_name} may not depend on itself")
        if dep_name in seen:
            raise PluginError(
                f"plugin {plugin_name} duplicate dependency {dep_name}")
        seen.add(dep_name)
        min_version = entry.get("min_version", "")
        if not isinstance(min_version, str) or (
                min_version and not _VERSION_RE.fullmatch(min_version)):
            raise PluginError(
                f"plugin {plugin_name} dependency min_version invalid")
        dependencies.append(PluginDependency(dep_name, min_version))
    return tuple(dependencies)


def _version_tuple(version: str) -> tuple[int, int, int]:
    return tuple(int(part) for part in version.split("."))  # type: ignore


def _validate_dependencies(plugins: dict[str, Plugin]) -> None:
    """跨插件依赖校验：存在性/最低版本/无环，坏依赖整体拒绝。"""
    for plugin in plugins.values():
        for dep in plugin.dependencies:
            target = plugins.get(dep.name)
            if target is None:
                raise PluginError(
                    f"plugin {plugin.name} depends on unknown "
                    f"plugin {dep.name}")
            if dep.min_version and _version_tuple(target.version) \
                    < _version_tuple(dep.min_version):
                raise PluginError(
                    f"plugin {plugin.name} requires {dep.name} "
                    f">={dep.min_version}, found {target.version}")
    visiting: set[str] = set()
    done: set[str] = set()

    def visit(name: str) -> None:
        if name in done:
            return
        if name in visiting:
            raise PluginError(f"plugin dependency cycle at {name}")
        visiting.add(name)
        for dep in plugins[name].dependencies:
            visit(dep.name)
        visiting.discard(name)
        done.add(name)

    for name in plugins:
        visit(name)


def load_plugins(plugins_dir: Path | None = None) -> dict[str, Plugin]:
    """加载目录下全部 *.json 清单；坏清单整体拒绝，不静默跳过。"""
    directory = Path(plugins_dir) if plugins_dir else DEFAULT_PLUGINS_DIR
    plugins: dict[str, Plugin] = {}
    tool_owners: dict[str, str] = {}
    if not directory.is_dir():
        return plugins
    paths = sorted(path for path in directory.glob("*.json")
                   if path.name != CATALOG_FILENAME)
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
    _validate_dependencies(plugins)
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
        missing = [dep.name for dep in plugin.dependencies
                   if dep.name not in current]
        if missing:
            raise PluginError(
                f"plugin {name} requires enabled dependencies "
                f"first: {missing}")
        current.add(name)
    else:
        dependents = sorted(
            other.name for other in plugins.values()
            if other.name in current
            and any(dep.name == name for dep in other.dependencies))
        if dependents:
            raise PluginError(
                f"plugin {name} is required by enabled plugins: "
                f"{dependents}; disable them first")
        current.discard(name)
    _save_enabled(data_dir, frozenset(current))
    return plugin


def enabled_plugins(plugins_dir: Path | None = None, *,
                    data_dir: Path) -> tuple[Plugin, ...]:
    """已启用插件（清单校验通过且状态显式启用）；其余不可用。"""
    plugins = load_plugins(plugins_dir)
    enabled = {name for name in load_enabled(data_dir)
               if name in plugins}
    # 状态被手工篡改时防御：依赖未启用的插件一律不算启用。
    changed = True
    while changed:
        changed = False
        for name in sorted(enabled):
            if any(dep.name not in enabled
                   for dep in plugins[name].dependencies):
                enabled.discard(name)
                changed = True
    return tuple(plugins[name] for name in sorted(enabled))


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
    try:
        usage = PluginUsageStore(data_dir).today_usage()
        quota = PluginUsageStore(data_dir).quota.to_dict()
    except PluginError:
        usage, quota = {}, None
    rows = []
    for plugin in sorted(plugins.values(), key=lambda item: item.name):
        row = plugin.to_dict(enabled=plugin.name in enabled)
        row["usage_today"] = usage.get(plugin.name, {
            "calls": 0, "output_chars": 0, "failures": 0, "tools": {}})
        rows.append(row)
    try:
        catalog = load_catalog(plugins_dir, plugins=plugins)
        catalog_info = {"entries": len(catalog), "error": None}
    except PluginError as exc:
        catalog_info = {"entries": 0, "error": str(exc)[:200]}
    return {"plugins": rows,
            "enabled_count": sum(1 for row in rows if row["enabled"]),
            "catalog": catalog_info, "quota": quota,
            "error": None}


def plugin_tool_owners(
        plugins: tuple[Plugin, ...]) -> dict[str, str]:
    """工具 ID → 所属插件名（配额统计/拦截用）。"""
    return {tool.tool_id: plugin.name
            for plugin in plugins for tool in plugin.tools}


# ------------------------------------------------------------ 插件目录
def load_catalog(plugins_dir: Path | None = None, *,
                 plugins: dict[str, Plugin] | None = None) -> list[dict]:
    """加载 plugins/catalog.json 并与清单严格交叉校验（防漂移）。

    目录文件缺失返回空列表（可选）；存在则每条必须与已装清单的
    名称/标题/分类/版本/评分/工具/依赖完全一致，漏登/过期报错。
    """
    directory = Path(plugins_dir) if plugins_dir else DEFAULT_PLUGINS_DIR
    path = directory / CATALOG_FILENAME
    if not path.exists():
        return []
    if path.is_symlink() or path.stat().st_size > MAX_PLUGIN_BYTES:
        raise PluginError("plugin catalog file refused")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError,
            RecursionError) as exc:
        raise PluginError("plugin catalog unreadable") from exc
    if not isinstance(data, dict) or set(data) - _CATALOG_FIELDS \
            or data.get("catalog_version") != 1 \
            or not isinstance(data.get("plugins"), list) \
            or len(data["plugins"]) > MAX_PLUGIN_FILES:
        raise PluginError("plugin catalog shape invalid")
    if plugins is None:
        plugins = load_plugins(directory)
    entries = []
    seen = set()
    for entry in data["plugins"]:
        if not isinstance(entry, dict) \
                or set(entry) - _CATALOG_ENTRY_FIELDS \
                or not _CATALOG_ENTRY_FIELDS <= set(entry):
            raise PluginError("plugin catalog entry invalid")
        name = entry["name"]
        if not isinstance(name, str) or name in seen:
            raise PluginError("plugin catalog duplicate/invalid name")
        seen.add(name)
        plugin = plugins.get(name)
        if plugin is None:
            raise PluginError(
                f"plugin catalog lists unknown plugin {name}")
        expected = {
            "title": plugin.title, "category": plugin.category,
            "version": plugin.version, "rating": plugin.rating,
            "description": plugin.description,
            "tools": [tool.tool_id for tool in plugin.tools],
            "dependencies": [dep.name for dep in plugin.dependencies],
        }
        for key, value in expected.items():
            if entry[key] != value:
                raise PluginError(
                    f"plugin catalog drift for {name}: {key}")
        if not isinstance(entry["builtin"], bool):
            raise PluginError("plugin catalog builtin must be boolean")
        entries.append(dict(entry))
    missing = set(plugins) - seen
    if missing:
        raise PluginError(
            f"plugin catalog missing entries: {sorted(missing)}")
    return sorted(entries, key=lambda item: item["name"])


def search_catalog(query: str, plugins_dir: Path | None = None, *,
                   data_dir: Path | None = None) -> list[dict]:
    """按名称/标题/分类/描述/工具检索插件目录（本地，零成本）。"""
    if not isinstance(query, str) or len(query) > 200:
        raise PluginError("catalog query invalid")
    entries = load_catalog(plugins_dir)
    enabled = load_enabled(data_dir) if data_dir is not None \
        else frozenset()
    needle = query.strip().casefold()
    rows = []
    for entry in entries:
        haystack = " ".join([
            entry["name"], entry["title"], entry["category"],
            entry["description"], " ".join(entry["tools"]),
        ]).casefold()
        if needle and needle not in haystack:
            continue
        row = dict(entry)
        row["enabled"] = entry["name"] in enabled
        rows.append(row)
    return rows


# ------------------------------------------------------ 沙箱资源配额
@dataclass(frozen=True)
class PluginQuota:
    """单插件每日资源配额：调用次数 + 输出字符（有界校验）。"""
    max_calls_per_day: int = DEFAULT_MAX_CALLS_PER_DAY
    max_output_chars_per_day: int = DEFAULT_MAX_OUTPUT_CHARS_PER_DAY

    def __post_init__(self):
        for value, cap in ((self.max_calls_per_day, 100_000),
                           (self.max_output_chars_per_day, 100_000_000)):
            if type(value) is not int or not 1 <= value <= cap:
                raise PluginError("plugin quota out of bounds")

    def to_dict(self) -> dict:
        return {"max_calls_per_day": self.max_calls_per_day,
                "max_output_chars_per_day":
                    self.max_output_chars_per_day}


class PluginUsageStore:
    """插件用量统计与配额拦截：data/plugin_usage.json（原子写）。

    损坏 fail-closed 报错（闭环据此拦截插件调用）；只记聚合计数，
    不记参数/产出内容。保留最近 31 天。
    """

    def __init__(self, data_dir: Path,
                 quota: PluginQuota | None = None):
        self.data_dir = Path(data_dir)
        self.quota = quota or PluginQuota()
        self._lock = threading.Lock()

    @property
    def _path(self) -> Path:
        return self.data_dir / USAGE_FILENAME

    def _load(self) -> dict:
        path = self._path
        if not path.exists():
            return {"days": {}}
        try:
            if path.stat().st_size > MAX_USAGE_BYTES:
                raise PluginError("plugin usage file too large")
            data = json.loads(path.read_text(encoding="utf-8"))
        except PluginError:
            raise
        except (OSError, UnicodeDecodeError, json.JSONDecodeError,
                RecursionError) as exc:
            raise PluginError("plugin usage file unreadable") from exc
        if not isinstance(data, dict) \
                or not isinstance(data.get("days"), dict):
            raise PluginError("plugin usage file invalid")
        return data

    @staticmethod
    def _today(now: datetime | None) -> str:
        return (now or datetime.now(timezone.utc)).date().isoformat()

    def today_usage(self, now: datetime | None = None) -> dict:
        data = self._load()
        day = data["days"].get(self._today(now), {})
        if not isinstance(day, dict):
            raise PluginError("plugin usage file invalid")
        usage = {}
        for name, row in day.items():
            if not isinstance(name, str) or not isinstance(row, dict):
                raise PluginError("plugin usage file invalid")
            usage[name] = {
                "calls": int(row.get("calls", 0)),
                "output_chars": int(row.get("output_chars", 0)),
                "failures": int(row.get("failures", 0)),
                "tools": dict(row.get("tools", {}))
                if isinstance(row.get("tools"), dict) else {},
            }
        return usage

    def check(self, plugin_name: str,
              now: datetime | None = None) -> tuple[bool, str]:
        """配额预检：超限返回 (False, 原因)，闭环据此拦截不发票据。"""
        row = self.today_usage(now).get(plugin_name)
        if row is None:
            return True, ""
        if row["calls"] >= self.quota.max_calls_per_day:
            return False, (
                f"插件 {plugin_name} 今日调用已达配额 "
                f"{self.quota.max_calls_per_day} 次")
        if row["output_chars"] >= self.quota.max_output_chars_per_day:
            return False, (
                f"插件 {plugin_name} 今日输出已达配额 "
                f"{self.quota.max_output_chars_per_day} 字符")
        return True, ""

    def record(self, plugin_name: str, tool_id: str, *,
               output_chars: int, success: bool,
               now: datetime | None = None) -> dict:
        if not _NAME_RE.fullmatch(plugin_name or "") \
                or not _TOOL_ID_RE.fullmatch(tool_id or "") \
                or type(output_chars) is not int or output_chars < 0:
            raise PluginError("plugin usage record invalid")
        with self._lock:
            data = self._load()
            days = data["days"]
            today = self._today(now)
            day = days.setdefault(today, {})
            if not isinstance(day, dict):
                raise PluginError("plugin usage file invalid")
            row = day.setdefault(plugin_name, {
                "calls": 0, "output_chars": 0, "failures": 0,
                "tools": {}})
            row["calls"] = int(row.get("calls", 0)) + 1
            row["output_chars"] = int(row.get("output_chars", 0)) \
                + output_chars
            if not success:
                row["failures"] = int(row.get("failures", 0)) + 1
            tools = row.setdefault("tools", {})
            tools[tool_id] = int(tools.get(tool_id, 0)) + 1
            for old in sorted(days)[:-31]:
                days.pop(old, None)
            data["updated_at"] = (
                now or datetime.now(timezone.utc)).isoformat()
            self.data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False,
                                      indent=2), encoding="utf-8")
            os.replace(tmp, self._path)
            return dict(row)
