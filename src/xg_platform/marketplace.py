"""插件与技能市场深化（本地、离线、只建议不自动变更）。

三件事，全部零成本/不联网：
1. 版本管理与更新检查：已装技能/插件清单 vs 离线更新清单
   （本地 JSON 文件，由 Cameron 自行取得/编写后放入），判定
   可更新/已最新/降级/平台不兼容；永不自动下载、安装或启用，
   技能内容变化后启用绑定哈希失效、须重新 enable 的口径不变。
   最新版平台不兼容/依赖冲突时回退次高可行版本并标注；
   依赖计划低于已装版本标 downgrade 并计 breaking。
2. 依赖冲突解决与兼容性矩阵：版本区间约束（>=min 且 <max）
   回溯求解（有界、确定性、选最高可行版本），无解时给出冲突
   原因；候选池/已装索引一律按 (kind, name) 区分同名技能与
   插件，依赖默认指向 plugin（可显式声明 kind），候选带平台
   约束并在求解时过滤；矩阵逐格标注依赖满足/缺失/过旧/过新
   与平台兼容。求解预算超限只降级该包，不整表失败。
3. 使用统计与推荐：插件用量（data/plugin_usage.json 聚合）+
   技能运行（agent_tasks 只读）+ 评分/分类亲和/更新状态，
   确定性打分推荐；只推荐，启用/安装仍须显式命令。elevated
   技能带风险标注且不吃「未启用」加分。

安全边界：离线清单严格 schema 校验（未知字段/重复键/重复包/
超限/控制字符与 bidi 文本拒绝，fail-closed），单 fd 限长读
防 TOCTOU 换 symlink/FIFO/大文件；离线清单未经签名验证，
输出一律标注来源可信度；只读本地数据，损坏数据源降级标注
（inventory_errors/usage_errors 透传到各结果）不崩溃；
不启动 Listener/SCM，不发真实请求。
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import stat as stat_module
import threading
import time
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__
from .plugins import (
    MAX_USAGE_BYTES, USAGE_FILENAME, PluginError, load_enabled as
    load_plugin_enabled, load_plugins)
from .skills import (
    SkillError, load_skill_state, load_skills, skill_enabled)

ROOT = Path(__file__).resolve().parents[2]
MANIFEST_FILENAME = "marketplace_updates.json"
MAX_MANIFEST_BYTES = 256 * 1024
MAX_MANIFEST_PACKAGES = 128
MAX_DEPENDENCIES = 8
MAX_CANDIDATES_PER_PACKAGE = 16
MAX_RESOLVE_PACKAGES = 64
MAX_RESOLVE_NODES = 20_000
# check-updates 全表共享求解预算 + 结果缓存，防多根包放大求解。
MAX_CHECK_UPDATES_NODES = 60_000
MAX_POOL_PACKAGES = 512
MAX_USAGE_ROWS = 10_000
# agent_tasks 只读统计围栏：库大小上限 + progress handler
# 时间/步数预算，防恶意/损坏大库拖死统计。
MAX_USAGE_DB_BYTES = 128 * 1024 * 1024
USAGE_DB_TIME_BUDGET_SECONDS = 2.0
USAGE_DB_PROGRESS_INTERVAL = 1_000
USAGE_DB_MAX_PROGRESS_CALLBACKS = 20_000
KINDS = frozenset({"skill", "plugin"})
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{2,63}")
# 与 skills/plugins 的 \d+\.\d+\.\d+ 同位宽（ASCII 数字），
# 不再用 {1,6} 把已装合法大版本判非法；超大整数转换失败
# 统一转 MarketplaceError（见 parse_version）。
_VERSION_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_MANIFEST_FIELDS = frozenset({"manifest_version", "generated_at",
                              "packages"})
_PACKAGE_FIELDS = frozenset({
    "kind", "name", "version", "dependencies", "platform",
    "notes"})
_DEPENDENCY_FIELDS = frozenset({
    "kind", "name", "min_version", "max_version_exclusive"})
_PLATFORM_FIELDS = frozenset({"min_version", "max_version_exclusive"})
# 控制字符（C0/DEL/C1）与双向文本覆盖字符：外部文本字段一律
# 拒绝，防终端/日志欺骗（bidi trojan 类），与 skills 同口径
# 并补齐 DEL/C1。
_BIDI_CHARS = frozenset(
    "\u202a\u202b\u202c\u202d\u202e"
    "\u2066\u2067\u2068\u2069\u200e\u200f\u061c\ufeff")
MANIFEST_TRUST = "unverified_offline_manifest"
MANIFEST_NOTICE = ("离线清单未经签名验证（本地文件来源不可信），"
                   "仅作更新参考，不自动安装/启用")


class MarketplaceError(ValueError):
    """离线清单/约束不合法（fail-closed，不降级猜测）。"""


# check-updates 精确求解缓存（有界，键含池指纹防陈旧）。
_RESOLVE_CACHE: dict[tuple, dict] = {}
_RESOLVE_CACHE_LOCK = threading.Lock()


class _BudgetExceeded(Exception):
    """内部信号：求解节点预算超限（降级该包，不整表失败）。"""


def _has_forbidden_text(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) <= 159
               or ch in _BIDI_CHARS for ch in value)


def _short_repr(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= 80 else text[:77] + "..."


def _normalize_errors(errors: Any) -> list[str]:
    """降级错误清单规范化：字符串化、截断、去重保序。"""
    if not errors:
        return []
    if isinstance(errors, dict):
        items = [f"{key}: {value}" for key, value in errors.items()
                 if value]
    elif isinstance(errors, (list, tuple)):
        items = [str(item) for item in errors if item]
    else:
        items = [str(errors)]
    seen: set[str] = set()
    result = []
    for item in items:
        item = item[:200]
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result[:20]


def _degradation_fields(inventory_errors: Any = (),
                        usage_errors: Any = None) -> dict:
    return {
        "inventory_errors": _normalize_errors(inventory_errors),
        "usage_errors": _normalize_errors(usage_errors),
        "manifest_trust": MANIFEST_TRUST,
        "manifest_notice": MANIFEST_NOTICE,
    }


# ------------------------------------------------------------ 版本工具
def parse_version(version: Any) -> tuple[int, int, int]:
    """解析 MAJOR.MINOR.PATCH；前导零规范化（01.0.0 == 1.0.0）。

    位宽与 skills/plugins 一致不限 6 位；超大整数（超过 Python
    int 转换上限）等 ValueError 统一转 MarketplaceError。
    """
    if not isinstance(version, str) or len(version) > 4096 \
            or not _VERSION_RE.fullmatch(version):
        raise MarketplaceError(
            f"version must be MAJOR.MINOR.PATCH: "
            f"{_short_repr(version)}")
    try:
        return tuple(int(part) for part in version.split("."))  # type: ignore
    except ValueError as exc:
        raise MarketplaceError(
            "version component too large") from exc


def compare_versions(left: str, right: str) -> int:
    a, b = parse_version(left), parse_version(right)
    return (a > b) - (a < b)


def update_kind(installed: str, available: str) -> str:
    """更新级别：none/downgrade/patch/minor/major（major=破坏性）。"""
    old, new = parse_version(installed), parse_version(available)
    if new == old:
        return "none"
    if new < old:
        return "downgrade"
    if new[0] != old[0]:
        return "major"
    if new[1] != old[1]:
        return "minor"
    return "patch"


@dataclass(frozen=True)
class VersionConstraint:
    """版本区间：>= min_version 且 < max_version_exclusive（均可选）。"""
    min_version: str = ""
    max_version_exclusive: str = ""

    def __post_init__(self):
        for value in (self.min_version, self.max_version_exclusive):
            if value:
                parse_version(value)
        if self.min_version and self.max_version_exclusive and \
                compare_versions(self.min_version,
                                 self.max_version_exclusive) >= 0:
            raise MarketplaceError(
                "empty version range: min >= max_version_exclusive")

    def satisfied_by(self, version: str) -> bool:
        if self.min_version and \
                compare_versions(version, self.min_version) < 0:
            return False
        if self.max_version_exclusive and compare_versions(
                version, self.max_version_exclusive) >= 0:
            return False
        return True

    def describe(self) -> str:
        parts = []
        if self.min_version:
            parts.append(f">={self.min_version}")
        if self.max_version_exclusive:
            parts.append(f"<{self.max_version_exclusive}")
        return ",".join(parts) or "任意版本"

    def to_dict(self) -> dict:
        return {"min_version": self.min_version,
                "max_version_exclusive": self.max_version_exclusive}


@dataclass(frozen=True)
class DependencyRequirement:
    """依赖需求；kind 默认 plugin（插件依赖口径）。

    kind="" 仅用于顶层需求（CLI 未指定类别）：求解时按候选池
    中实际存在的 kind 解析，同名跨 kind 并存则判歧义冲突，
    绝不跨 kind 合并。依赖条目中的 "" 同样按 plugin 处理。
    """
    name: str
    constraint: VersionConstraint = field(
        default_factory=VersionConstraint)
    kind: str = "plugin"

    def __post_init__(self):
        if not isinstance(self.name, str) \
                or not _NAME_RE.fullmatch(self.name):
            raise MarketplaceError(
                f"requirement name invalid: {_short_repr(self.name)}")
        if self.kind not in KINDS and self.kind != "":
            raise MarketplaceError(
                f"requirement kind invalid: {_short_repr(self.kind)}")
        if not isinstance(self.constraint, VersionConstraint):
            raise MarketplaceError("requirement constraint invalid")

    def to_dict(self) -> dict:
        return {"kind": self.kind, "name": self.name,
                **self.constraint.to_dict()}


def parse_requirement(text: Any) -> DependencyRequirement:
    """解析 ``[skill:|plugin:]name>=1.0.0,<2.0.0`` 依赖需求。"""
    if not isinstance(text, str) or not text.strip() or len(text) > 200 \
            or _has_forbidden_text(text):
        raise MarketplaceError(
            f"requirement invalid: {_short_repr(text)}")
    match = re.fullmatch(
        r"(?:(skill|plugin):)?([a-z][a-z0-9_]{2,63})"
        r"((?:>=[0-9.]+|<[0-9.]+)(?:,(?:>=[0-9.]+|<[0-9.]+))?)?",
        text.strip())
    if not match:
        raise MarketplaceError(
            f"requirement must be [kind:]name[>=min][,<max]: "
            f"{_short_repr(text)}")
    min_version = max_version = ""
    for clause in (match.group(3) or "").split(","):
        if clause.startswith(">="):
            if min_version:
                raise MarketplaceError(
                    f"duplicate >= in {_short_repr(text)}")
            min_version = clause[2:]
        elif clause.startswith("<"):
            if max_version:
                raise MarketplaceError(
                    f"duplicate < in {_short_repr(text)}")
            max_version = clause[1:]
    return DependencyRequirement(
        match.group(2), VersionConstraint(min_version, max_version),
        kind=match.group(1) or "")


# ------------------------------------------------------------ 离线清单
@dataclass(frozen=True)
class ManifestPackage:
    kind: str
    name: str
    version: str
    dependencies: tuple[DependencyRequirement, ...] = ()
    platform: VersionConstraint = field(default_factory=VersionConstraint)
    notes: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind, "name": self.name,
            "version": self.version,
            "dependencies": [dep.to_dict() for dep in self.dependencies],
            "platform": self.platform.to_dict(), "notes": self.notes,
        }


def _parse_constraint(raw: Any, *, fields: frozenset,
                      what: str) -> VersionConstraint:
    if raw is None:
        return VersionConstraint()
    if not isinstance(raw, dict) or set(raw) - fields:
        raise MarketplaceError(f"{what} constraint invalid")
    min_version = raw.get("min_version", "")
    max_version = raw.get("max_version_exclusive", "")
    if not isinstance(min_version, str) \
            or not isinstance(max_version, str):
        raise MarketplaceError(f"{what} constraint invalid")
    return VersionConstraint(min_version, max_version)


def parse_manifest_document(
        data: Any) -> tuple[tuple[ManifestPackage, ...], str]:
    """校验离线更新清单，返回 (包清单, generated_at)。

    任何越界/未知字段/规范化后重复版本整体拒绝。
    """
    if not isinstance(data, dict) or set(data) - _MANIFEST_FIELDS \
            or type(data.get("manifest_version")) is not int \
            or data.get("manifest_version") != 1 \
            or not isinstance(data.get("packages"), list) \
            or len(data["packages"]) > MAX_MANIFEST_PACKAGES:
        raise MarketplaceError("offline manifest shape invalid")
    generated = data.get("generated_at", "")
    if not isinstance(generated, str) or len(generated) > 64 \
            or _has_forbidden_text(generated):
        raise MarketplaceError("offline manifest generated_at invalid")
    packages: list[ManifestPackage] = []
    seen: set[tuple[str, str, tuple[int, int, int]]] = set()
    per_package: dict[tuple[str, str], int] = {}
    for entry in data["packages"]:
        if not isinstance(entry, dict) \
                or set(entry) - _PACKAGE_FIELDS \
                or not {"kind", "name", "version"} <= set(entry):
            raise MarketplaceError("offline manifest package invalid")
        kind, name, version = (entry["kind"], entry["name"],
                               entry["version"])
        if kind not in KINDS or not isinstance(name, str) \
                or not _NAME_RE.fullmatch(name):
            raise MarketplaceError(
                f"offline manifest package identity invalid: "
                f"{_short_repr(kind)}/{_short_repr(name)}")
        version_key = parse_version(version)
        # 规范化查重：1.0.0 与 01.0.0 视为同一版本重复。
        key = (kind, name, version_key)
        if key in seen:
            raise MarketplaceError(
                f"offline manifest duplicate package {kind}:{name} "
                f"{version}")
        seen.add(key)
        per_package[(kind, name)] = per_package.get((kind, name), 0) + 1
        if per_package[(kind, name)] > MAX_CANDIDATES_PER_PACKAGE:
            raise MarketplaceError(
                f"too many versions for {kind}:{name}")
        raw_deps = entry.get("dependencies", [])
        if not isinstance(raw_deps, list) \
                or len(raw_deps) > MAX_DEPENDENCIES:
            raise MarketplaceError(
                f"offline manifest dependencies invalid: {name}")
        dependencies = []
        dep_keys: set[tuple[str, str]] = set()
        for raw in raw_deps:
            if not isinstance(raw, dict) \
                    or set(raw) - _DEPENDENCY_FIELDS \
                    or "name" not in raw:
                raise MarketplaceError(
                    f"offline manifest dependency invalid: {name}")
            dep_name = raw["name"]
            dep_kind = raw.get("kind", "plugin")
            if not isinstance(dep_name, str) \
                    or not _NAME_RE.fullmatch(dep_name) \
                    or dep_kind not in KINDS \
                    or (dep_kind, dep_name) == (kind, name) \
                    or (dep_kind, dep_name) in dep_keys:
                raise MarketplaceError(
                    f"offline manifest dependency invalid: {name}")
            dep_keys.add((dep_kind, dep_name))
            dependencies.append(DependencyRequirement(
                dep_name, _parse_constraint(
                    raw, fields=_DEPENDENCY_FIELDS,
                    what=f"dependency {dep_name}"), kind=dep_kind))
        platform = _parse_constraint(
            entry.get("platform"), fields=_PLATFORM_FIELDS,
            what=f"platform {name}")
        notes = entry.get("notes", "")
        if not isinstance(notes, str) or len(notes) > 500 \
                or _has_forbidden_text(notes):
            raise MarketplaceError(
                f"offline manifest notes invalid: {name}")
        packages.append(ManifestPackage(
            kind, name, version, tuple(dependencies), platform, notes))
    return tuple(packages), generated


def parse_manifest(data: Any) -> tuple[ManifestPackage, ...]:
    """校验离线更新清单；任何越界/未知字段整体拒绝。"""
    return parse_manifest_document(data)[0]


def _is_reparse_point(info: Any) -> bool:
    """Windows reparse point（symlink/junction）尽量查。"""
    return bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _read_limited_bytes(path: Path, max_bytes: int,
                        what: str) -> bytes:
    """单 fd 围栏读（同 skills._read_limited 口径并补 FIFO）。

    lstat 预检拒 symlink/reparse/非普通文件；os.open 带
    O_NOFOLLOW（有则用）+ O_NONBLOCK（竞态换 FIFO 时打开
    不挂死），打开后同一 fd fstat 复核普通文件/reparse/
    大小并限长 read；竞态换 symlink/FIFO/大文件/删除一律
    MarketplaceError，不挂死不 traceback。Windows 无
    O_NOFOLLOW，靠 lstat 与 fstat 的文件身份（dev/ino）
    一致性兜底，换文件即拒绝。
    """
    path = Path(path)
    try:
        before = os.lstat(path)
    except OSError as exc:
        raise MarketplaceError(
            f"{what} refused (unreadable): {path.name}") from exc
    if stat_module.S_ISLNK(before.st_mode) \
            or _is_reparse_point(before) \
            or not stat_module.S_ISREG(before.st_mode):
        raise MarketplaceError(f"{what} refused: {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) \
        | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise MarketplaceError(
            f"{what} refused (unreadable): {path.name}") from exc
    try:
        info = os.fstat(fd)
        if not stat_module.S_ISREG(info.st_mode) \
                or _is_reparse_point(info):
            raise MarketplaceError(f"{what} refused: {path.name}")
        if before.st_ino and info.st_ino and (
                (before.st_dev, before.st_ino)
                != (info.st_dev, info.st_ino)):
            raise MarketplaceError(
                f"{what} refused (changed while opening): "
                f"{path.name}")
        if info.st_size > max_bytes:
            raise MarketplaceError(f"{what} too large: {path.name}")
        chunks = []
        remaining = max_bytes + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except MarketplaceError:
        raise
    except OSError as exc:
        raise MarketplaceError(
            f"{what} unreadable: {path.name}") from exc
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise MarketplaceError(f"{what} too large: {path.name}")
    return data


def _loads_strict(raw: bytes, what: str) -> Any:
    """严格 JSON：重复键拒绝、NaN/Infinity 拒绝、超大整数降级。

    object_pairs_hook 在任意层级查重复键；parse_constant 拒
    NaN/Infinity/-Infinity；int 位数超限等 ValueError 与解码/
    语法/递归错误统一转 MarketplaceError。
    """
    def no_duplicates(pairs: list) -> dict:
        obj: dict = {}
        for key, value in pairs:
            if key in obj:
                raise MarketplaceError(
                    f"{what} duplicate JSON key: "
                    f"{_short_repr(key)}")
            obj[key] = value
        return obj

    def no_constants(value: str) -> Any:
        raise MarketplaceError(
            f"{what} non-finite number refused: {value}")

    try:
        return json.loads(raw.decode("utf-8"),
                          object_pairs_hook=no_duplicates,
                          parse_constant=no_constants)
    except MarketplaceError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise MarketplaceError(f"{what} unreadable") from exc


def load_manifest_document(
        path: Path) -> tuple[tuple[ManifestPackage, ...], str]:
    """限长读离线清单文件（拒绝符号链接/FIFO/超大/坏 JSON）。"""
    raw = _read_limited_bytes(Path(path), MAX_MANIFEST_BYTES,
                              "offline manifest")
    return parse_manifest_document(
        _loads_strict(raw, "offline manifest"))


def load_manifest(path: Path) -> tuple[ManifestPackage, ...]:
    """限长读离线清单文件（拒绝符号链接/FIFO/超大/坏 JSON）。"""
    return load_manifest_document(path)[0]


# ------------------------------------------------------------ 已装清单
def collect_inventory(*, skills_dir: Path | None = None,
                      plugins_dir: Path | None = None,
                      data_dir: Path) -> dict:
    """已装技能/插件统一清单（版本/启用/分类/评分/依赖）。

    单个数据源损坏（含超大整数等 ValueError）降级记 errors，
    另一数据源照常返回，不整表崩溃。
    """
    data_dir = Path(data_dir)
    rows: list[dict] = []
    errors: list[str] = []
    try:
        skills = load_skills(skills_dir)
        state = load_skill_state(data_dir)
        for skill in sorted(skills.values(), key=lambda s: s.name):
            rows.append({
                "kind": "skill", "name": skill.name,
                "title": skill.title, "version": skill.version,
                "category": skill.category, "rating": skill.rating,
                "enabled": skill_enabled(skill.name, state, skill),
                "risk_level": skill.risk_level,
                "dependencies": [],
                "description": skill.description,
            })
    except (SkillError, ValueError, OSError) as exc:
        errors.append(f"skills: {exc}"[:200])
    try:
        plugins = load_plugins(plugins_dir)
        enabled = load_plugin_enabled(data_dir)
        for plugin in sorted(plugins.values(), key=lambda p: p.name):
            rows.append({
                "kind": "plugin", "name": plugin.name,
                "title": plugin.title, "version": plugin.version,
                "category": plugin.category, "rating": plugin.rating,
                "enabled": plugin.name in enabled,
                "risk_level": "standard",
                "dependencies": [
                    {"kind": "plugin", "name": dep.name,
                     "min_version": dep.min_version,
                     "max_version_exclusive": ""}
                    for dep in plugin.dependencies],
                "description": plugin.description,
            })
    except (PluginError, ValueError, OSError) as exc:
        errors.append(f"plugins: {exc}"[:200])
    return {"packages": rows, "platform_version": __version__,
            "errors": errors,
            "inventory_errors": list(errors)}


def _installed_index(inventory: list[dict]) -> dict[tuple[str, str], dict]:
    """已装索引按 (kind, name)，同名技能/插件互不覆盖。"""
    index: dict[tuple[str, str], dict] = {}
    for row in inventory:
        if not isinstance(row, dict):
            raise MarketplaceError("inventory row invalid")
        kind, name = row.get("kind"), row.get("name")
        if kind not in KINDS or not isinstance(name, str) \
                or not _NAME_RE.fullmatch(name):
            raise MarketplaceError(
                f"inventory identity invalid: "
                f"{_short_repr(kind)}/{_short_repr(name)}")
        parse_version(row.get("version"))
        index[(kind, name)] = row
    return index


def _row_dependencies(row: dict) -> tuple[DependencyRequirement, ...]:
    deps = []
    for dep in row.get("dependencies") or []:
        if not isinstance(dep, dict) or "name" not in dep:
            raise MarketplaceError(
                f"inventory dependency invalid: {row.get('name')}")
        deps.append(DependencyRequirement(
            dep["name"],
            VersionConstraint(dep.get("min_version", "") or "",
                              dep.get("max_version_exclusive", "")
                              or ""),
            kind=dep.get("kind") or "plugin"))
    return tuple(deps)


# ------------------------------------------------------------ 依赖求解
@dataclass(frozen=True)
class Candidate:
    """求解候选：(kind, name, version) + 依赖 + 平台约束。"""
    name: str
    version: str
    dependencies: tuple[DependencyRequirement, ...] = ()
    kind: str = "plugin"
    platform: VersionConstraint = field(
        default_factory=VersionConstraint)

    def __post_init__(self):
        if not isinstance(self.name, str) \
                or not _NAME_RE.fullmatch(self.name):
            raise MarketplaceError(
                f"candidate name invalid: {_short_repr(self.name)}")
        if self.kind not in KINDS:
            raise MarketplaceError(
                f"candidate kind invalid: {_short_repr(self.kind)}")
        parse_version(self.version)
        if not isinstance(self.platform, VersionConstraint):
            raise MarketplaceError("candidate platform invalid")
        for dep in self.dependencies:
            if not isinstance(dep, DependencyRequirement):
                raise MarketplaceError("candidate dependency invalid")

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind, self.name)


def _normalize_pool(
        available: dict) -> dict[tuple[str, str], list[Candidate]]:
    """候选池规范化为 (kind, name) 索引，版本降序规范化去重。

    兼容旧调用的裸名键（kind 取候选自身 kind，默认 plugin）；
    同名跨 kind 分池，绝不合并。
    """
    if not isinstance(available, dict) \
            or len(available) > MAX_POOL_PACKAGES:
        raise MarketplaceError("candidate pool invalid/too large")
    pool: dict[tuple[str, str], list[Candidate]] = {}
    for key, candidates in available.items():
        if not isinstance(candidates, (list, tuple)) \
                or len(candidates) > MAX_CANDIDATES_PER_PACKAGE + 8:
            raise MarketplaceError(
                f"too many candidates for {_short_repr(key)}")
        for cand in candidates:
            if not isinstance(cand, Candidate):
                raise MarketplaceError("candidate invalid")
            if isinstance(key, tuple):
                if key != cand.key:
                    raise MarketplaceError(
                        f"candidate pool key mismatch: "
                        f"{_short_repr(key)}")
            elif key != cand.name:
                raise MarketplaceError(
                    f"candidate pool key mismatch: "
                    f"{_short_repr(key)}")
            pool.setdefault(cand.key, []).append(cand)
    normalized: dict[tuple[str, str], list[Candidate]] = {}
    for key, candidates in pool.items():
        unique: dict[tuple[int, int, int], Candidate] = {}
        for cand in candidates:
            # 规范化版本去重：01.0.0 与 1.0.0 只留先到者。
            unique.setdefault(parse_version(cand.version), cand)
        # 清单上限 16 版 + 已装版可共存，留少量余量仍有界。
        if len(unique) > MAX_CANDIDATES_PER_PACKAGE + 8:
            raise MarketplaceError(
                f"too many candidates for {key[0]}:{key[1]}")
        normalized[key] = sorted(
            unique.values(),
            key=lambda c: parse_version(c.version), reverse=True)
    return normalized


def _normalize_installed(installed: Any) -> dict[tuple[str, str], str]:
    """已装版本表规范化：键可为 (kind, name)/"kind:name"/裸名。

    裸名按 plugin 口径（旧调用兼容）；新代码应传 (kind, name)。
    """
    result: dict[tuple[str, str], str] = {}
    if not installed:
        return result
    if isinstance(installed, (list, tuple)):
        for row in installed:
            if isinstance(row, dict) and row.get("kind") in KINDS \
                    and isinstance(row.get("name"), str):
                parse_version(row.get("version"))
                result[(row["kind"], row["name"])] = row["version"]
        return result
    if not isinstance(installed, dict):
        raise MarketplaceError("installed map invalid")
    for key, version in installed.items():
        if isinstance(key, tuple) and len(key) == 2:
            kind, name = key
        elif isinstance(key, str) and ":" in key:
            kind, name = key.split(":", 1)
        elif isinstance(key, str):
            kind, name = "plugin", key
        else:
            raise MarketplaceError("installed map key invalid")
        if kind not in KINDS or not _NAME_RE.fullmatch(str(name)):
            raise MarketplaceError("installed map key invalid")
        parse_version(version)
        result[(kind, name)] = version
    return result


def _dependency_changes(selected: dict[tuple[str, str], Candidate],
                        installed: dict[tuple[str, str], str]
                        ) -> tuple[list[dict], list[dict]]:
    """计划 vs 已装逐包标注；低于已装 = downgrade 计 breaking。"""
    changes, downgrades = [], []
    for key in sorted(selected):
        cand = selected[key]
        current = installed.get(key)
        if current is None:
            change = "new_install"
        else:
            kind = update_kind(current, cand.version)
            change = {"none": "same", "downgrade": "downgrade"}.get(
                kind, "upgrade")
        entry = {
            "kind": key[0], "name": key[1],
            "installed_version": current,
            "planned_version": cand.version,
            "change": change,
            "downgrade": change == "downgrade",
            "breaking": change == "downgrade",
        }
        changes.append(entry)
        if entry["downgrade"]:
            downgrades.append(entry)
    return changes, downgrades


def resolve_dependencies(
        requirements: list[DependencyRequirement] | tuple,
        available: dict, *,
        platform_version: str = __version__,
        node_budget: int = MAX_RESOLVE_NODES,
        installed: Any = None,
        inventory_errors: Any = (),
        usage_errors: Any = None) -> dict:
    """回溯求解版本区间约束：选最高可行版本，确定性、有界。

    候选池/需求按 (kind, name) 区分，依赖默认 plugin，候选
    平台约束按 platform_version 过滤。返回 {status, selected,
    selected_packages, install_order, install_order_packages,
    conflicts, budget_exceeded, nodes_used, dependency_changes,
    downgrades, breaking, inventory_errors, usage_errors, ...}。
    install_order 为依赖先行拓扑序（同名跨 kind 时用
    kind:name 消歧）；环/缺失/区间无交集/平台不兼容判
    conflict 并说明原因；预算超限降级为 conflict 并注明
    预算，不抛错整表失败，永不静默降级。
    """
    parse_version(platform_version)
    if type(node_budget) is not int or node_budget < 1:
        raise MarketplaceError("resolve node budget invalid")
    if len(requirements) > MAX_RESOLVE_PACKAGES:
        raise MarketplaceError("too many requirements")
    pool = _normalize_pool(available)
    installed_map = _normalize_installed(installed)
    degradation = _degradation_fields(inventory_errors, usage_errors)

    def conflict_result(conflicts: list[str], nodes: int,
                        budget: bool = False) -> dict:
        return {"status": "conflict", "selected": {},
                "selected_packages": [], "install_order": [],
                "install_order_packages": [],
                "conflicts": sorted(set(conflicts))[:20],
                "budget_exceeded": budget, "nodes_used": nodes,
                "dependency_changes": [], "downgrades": [],
                "breaking": False, **degradation}

    # 顶层需求定 kind：显式 kind 直接用；未指定（""）按池中
    # 实际 kind 解析，跨 kind 同名并存判歧义，缺失按 plugin
    # 报缺失（依赖默认口径）。
    initial: dict[tuple[str, str], list[VersionConstraint]] = {}
    for req in requirements:
        if not isinstance(req, DependencyRequirement):
            raise MarketplaceError("requirement invalid")
        if req.kind:
            key = (req.kind, req.name)
        else:
            kinds = sorted(kind for kind, name in pool
                           if name == req.name)
            if len(kinds) > 1:
                return conflict_result(
                    [f"{req.name} 同名跨 kind 并存"
                     f"（{'/'.join(kinds)}），请用 skill:{req.name} "
                     f"或 plugin:{req.name} 指定类别"], 0)
            key = (kinds[0] if kinds else "plugin", req.name)
        initial.setdefault(key, []).append(req.constraint)

    conflicts: list[str] = []
    nodes = [0]

    def search(constraints: dict[tuple[str, str],
                                 list[VersionConstraint]],
               selected: dict[tuple[str, str], Candidate]
               ) -> dict | None:
        nodes[0] += 1
        if nodes[0] > node_budget:
            raise _BudgetExceeded
        pending = [key for key in constraints if key not in selected]
        if not pending:
            return dict(selected)
        if len(constraints) > MAX_RESOLVE_PACKAGES:
            conflicts.append("依赖包数量超过上限")
            return None
        key = sorted(pending)[0]
        label = f"{key[0]}:{key[1]}"
        candidates = pool.get(key)
        if not candidates:
            note = "（清单缺失）"
            if degradation["inventory_errors"]:
                note = "（清单缺失，且已装清单降级，状态未知）"
            conflicts.append(f"{label} 无可用版本{note}")
            return None
        platform_ok = [cand for cand in candidates
                       if cand.platform.satisfied_by(platform_version)]
        if not platform_ok:
            wanted = "/".join(sorted({
                cand.platform.describe() for cand in candidates}))
            conflicts.append(
                f"{label} 全部版本平台不兼容（要求 {wanted}，"
                f"平台 {platform_version}）")
            return None
        viable = [cand for cand in platform_ok if all(
            constraint.satisfied_by(cand.version)
            for constraint in constraints[key])]
        if not viable:
            wanted = " 且 ".join(
                c.describe() for c in constraints[key])
            have = "/".join(c.version for c in platform_ok)
            conflicts.append(
                f"{label} 无版本同时满足 {wanted}（可用：{have}）")
            return None
        for cand in viable:
            next_constraints = {k: list(v)
                                for k, v in constraints.items()}
            next_selected = dict(selected)
            next_selected[key] = cand
            ok = True
            for dep in cand.dependencies:
                dep_key = (dep.kind or "plugin", dep.name)
                if dep_key in next_selected:
                    chosen = next_selected[dep_key]
                    if not dep.constraint.satisfied_by(chosen.version):
                        conflicts.append(
                            f"{label} {cand.version} 要求 "
                            f"{dep_key[0]}:{dep_key[1]} "
                            f"{dep.constraint.describe()}，已选 "
                            f"{chosen.version} 不满足")
                        ok = False
                        break
                next_constraints.setdefault(dep_key, []).append(
                    dep.constraint)
            if not ok:
                continue
            # 环检测：已选图出现环则该分支无效。
            if _has_cycle(next_selected):
                conflicts.append(f"{label} {cand.version} 引入依赖环")
                continue
            solved = search(next_constraints, next_selected)
            if solved is not None:
                return solved
        return None

    try:
        selected = search(initial, {})
    except _BudgetExceeded:
        return conflict_result(
            [f"依赖求解预算超限（节点预算 {node_budget}），"
             "该包降级为冲突，未整表失败"],
            nodes[0], budget=True)
    if selected is None:
        return conflict_result(conflicts, nodes[0])
    order_keys = _topological_order(selected)
    # selected/install_order 旧口径裸名；同名跨 kind 并存时
    # 用 kind:name 消歧，避免合并覆盖。
    name_counts: dict[str, int] = {}
    for _kind, name in selected:
        name_counts[name] = name_counts.get(name, 0) + 1

    def display(key: tuple[str, str]) -> str:
        return key[1] if name_counts[key[1]] == 1 \
            else f"{key[0]}:{key[1]}"

    changes, downgrades = _dependency_changes(selected, installed_map)
    return {
        "status": "resolved",
        "selected": {display(key): selected[key].version
                     for key in sorted(selected)},
        "selected_packages": [
            {"kind": key[0], "name": key[1],
             "version": selected[key].version}
            for key in sorted(selected)],
        "install_order": [display(key) for key in order_keys],
        "install_order_packages": [
            f"{key[0]}:{key[1]}" for key in order_keys],
        "conflicts": [],
        "budget_exceeded": False,
        "nodes_used": nodes[0],
        "dependency_changes": changes,
        "downgrades": downgrades,
        "breaking": bool(downgrades),
        **degradation,
    }


def _has_cycle(selected: dict[tuple[str, str], Candidate]) -> bool:
    visiting: set[tuple[str, str]] = set()
    done: set[tuple[str, str]] = set()

    def visit(key: tuple[str, str]) -> bool:
        if key in done:
            return False
        if key in visiting:
            return True
        visiting.add(key)
        for dep in selected[key].dependencies:
            dep_key = (dep.kind or "plugin", dep.name)
            if dep_key in selected and visit(dep_key):
                return True
        visiting.discard(key)
        done.add(key)
        return False

    return any(visit(key) for key in list(selected))


def _topological_order(
        selected: dict[tuple[str, str], Candidate]
        ) -> list[tuple[str, str]]:
    order: list[tuple[str, str]] = []
    done: set[tuple[str, str]] = set()

    def visit(key: tuple[str, str]) -> None:
        if key in done or key not in selected:
            return
        done.add(key)
        for dep in selected[key].dependencies:
            visit((dep.kind or "plugin", dep.name))
        order.append(key)

    for key in sorted(selected):
        visit(key)
    return order


def available_from_manifest(
        packages: tuple[ManifestPackage, ...],
        inventory: list[dict]
        ) -> dict[tuple[str, str], list[Candidate]]:
    """求解候选池：离线清单版本 + 已装版本，按 (kind, name) 分池。

    清单候选带平台约束；依赖按声明 kind（默认 plugin）引用，
    同名技能/插件绝不合并。清单同版本优先于已装同版本
    （带依赖/平台信息），规范化版本去重在求解时完成。
    """
    pool: dict[tuple[str, str], list[Candidate]] = {}
    for pkg in packages:
        pool.setdefault((pkg.kind, pkg.name), []).append(Candidate(
            pkg.name, pkg.version, pkg.dependencies,
            kind=pkg.kind, platform=pkg.platform))
    for row in inventory:
        kind, name = row.get("kind"), row.get("name")
        if kind not in KINDS or not isinstance(name, str):
            raise MarketplaceError("inventory identity invalid")
        pool.setdefault((kind, name), []).append(Candidate(
            name, row["version"], _row_dependencies(row), kind=kind))
    return pool


# ------------------------------------------------------------ 更新检查
def check_updates(inventory: list[dict],
                  packages: tuple[ManifestPackage, ...], *,
                  platform_version: str = __version__,
                  inventory_errors: Any = (),
                  usage_errors: Any = None) -> dict:
    """已装 vs 离线清单：逐包判定更新状态（只报告，不安装）。

    最新版平台不兼容/依赖冲突/预算超限时回退次高可行版本
    并标注 skipped_versions/fallback_from_latest；依赖计划
    低于已装标 downgrade 计 breaking。全表共享求解预算并
    缓存精确版本求解结果，预算耗尽只降级剩余包。已装清单
    降级时，清单包的未装状态标注未知，不冒充新包。
    """
    parse_version(platform_version)
    installed_index = _installed_index(inventory)
    installed_map = {key: row["version"]
                     for key, row in installed_index.items()}
    degradation = _degradation_fields(inventory_errors, usage_errors)
    degraded = bool(degradation["inventory_errors"])
    by_key: dict[tuple[str, str], list[ManifestPackage]] = {}
    for pkg in packages:
        by_key.setdefault((pkg.kind, pkg.name), []).append(pkg)
    for candidates in by_key.values():
        candidates.sort(key=lambda p: parse_version(p.version),
                        reverse=True)
    pool = available_from_manifest(packages, inventory)
    budget = [MAX_CHECK_UPDATES_NODES]
    # 精确求解结果缓存：键含候选池/已装/平台指纹，池变化
    # 自动失效；重复 check-updates（多根/轮询）不重复求解
    # 放大。预算降级结果不入缓存，后续有预算时可重试。
    pool_fingerprint = tuple(sorted(
        (cand.kind, cand.name, parse_version(cand.version),
         tuple((dep.kind, dep.name, dep.constraint.min_version,
                dep.constraint.max_version_exclusive)
               for dep in cand.dependencies),
         cand.platform.min_version,
         cand.platform.max_version_exclusive)
        for candidates in pool.values() for cand in candidates))
    installed_fingerprint = tuple(sorted(installed_map.items()))

    def resolve_exact(pkg: ManifestPackage) -> dict:
        """精确锁定目标版本验依赖（带全局预算与缓存）。"""
        cache_key = (pkg.kind, pkg.name, parse_version(pkg.version),
                     pool_fingerprint, installed_fingerprint,
                     platform_version)
        with _RESOLVE_CACHE_LOCK:
            cached = _RESOLVE_CACHE.get(cache_key)
        if cached is not None:
            plan = deepcopy(cached)
            plan["inventory_errors"] = \
                degradation["inventory_errors"]
            plan["usage_errors"] = degradation["usage_errors"]
            return plan
        if budget[0] < 1:
            return {
                "status": "conflict", "selected": {},
                "selected_packages": [], "install_order": [],
                "install_order_packages": [],
                "conflicts": ["依赖求解全局预算超限"
                              f"（{MAX_CHECK_UPDATES_NODES} 节点），"
                              "该包降级为冲突"],
                "budget_exceeded": True, "nodes_used": 0,
                "dependency_changes": [], "downgrades": [],
                "breaking": False}
        exact_pool = dict(pool)
        exact_pool[(pkg.kind, pkg.name)] = [Candidate(
            pkg.name, pkg.version, pkg.dependencies,
            kind=pkg.kind, platform=pkg.platform)]
        plan = resolve_dependencies(
            [DependencyRequirement(pkg.name, kind=pkg.kind)],
            exact_pool, platform_version=platform_version,
            node_budget=min(MAX_RESOLVE_NODES, budget[0]),
            installed=installed_map,
            inventory_errors=degradation["inventory_errors"],
            usage_errors=degradation["usage_errors"])
        budget[0] -= plan["nodes_used"]
        if not plan["budget_exceeded"]:
            with _RESOLVE_CACHE_LOCK:
                if len(_RESOLVE_CACHE) >= 128:
                    _RESOLVE_CACHE.clear()
                _RESOLVE_CACHE[cache_key] = deepcopy(plan)
        return plan

    def try_candidates(
            candidates: list[ManifestPackage]
            ) -> tuple[ManifestPackage | None, dict | None, list[dict]]:
        """从高到低找首个平台兼容且依赖可行的版本（M9 回退）。"""
        skipped: list[dict] = []
        first_plan: dict | None = None
        for pkg in candidates:
            if not pkg.platform.satisfied_by(platform_version):
                skipped.append({
                    "version": pkg.version,
                    "reason": "incompatible_platform",
                    "platform_constraint": pkg.platform.describe()})
                continue
            plan = resolve_exact(pkg)
            if first_plan is None:
                first_plan = plan
            if plan["status"] == "resolved":
                return pkg, plan, skipped
            skipped.append({
                "version": pkg.version,
                "reason": "budget_exceeded"
                if plan["budget_exceeded"]
                else "dependency_conflict",
                "conflicts": plan["conflicts"]})
        return None, first_plan, skipped

    rows = []
    summary = {"update_available": 0, "up_to_date": 0,
               "not_in_manifest": 0, "incompatible": 0, "conflict": 0,
               "budget_exceeded": 0, "downgrade": 0}
    for key in sorted(installed_index):
        row = installed_index[key]
        candidates = by_key.get(key, [])
        base = {"kind": key[0], "name": key[1],
                "installed_version": row["version"],
                "enabled": bool(row.get("enabled")),
                "target_version": None,
                "fallback_from_latest": None,
                "skipped_versions": [],
                "dependency_changes": [], "downgrades": []}
        if not candidates:
            rows.append({**base, "status": "not_in_manifest",
                         "latest_version": None, "update_kind": None,
                         "breaking": False, "notes": ""})
            summary["not_in_manifest"] += 1
            continue
        latest = candidates[0]
        latest_kind = update_kind(row["version"], latest.version)
        if latest_kind in ("none", "downgrade"):
            rows.append({**base, "status": "up_to_date",
                         "latest_version": latest.version,
                         "update_kind": latest_kind, "breaking": False,
                         "notes": latest.notes})
            summary["up_to_date"] += 1
            continue
        newer = [pkg for pkg in candidates
                 if compare_versions(pkg.version,
                                     row["version"]) > 0]
        chosen, plan, skipped = try_candidates(newer)
        if chosen is None or plan is None:
            budget_hit = any(item["reason"] == "budget_exceeded"
                             for item in skipped)
            platform_only = all(
                item["reason"] == "incompatible_platform"
                for item in skipped)
            status = "incompatible_platform" if platform_only \
                else "dependency_conflict"
            conflicts = []
            for item in skipped:
                conflicts.extend(item.get("conflicts", []))
            rows.append({**base, "status": status,
                         "latest_version": latest.version,
                         "update_kind": latest_kind,
                         "breaking": latest_kind == "major",
                         "platform_constraint":
                             latest.platform.describe(),
                         "conflicts": sorted(set(conflicts))[:20],
                         "budget_exceeded": budget_hit,
                         "skipped_versions": skipped,
                         "notes": latest.notes})
            summary["incompatible" if platform_only
                    else "conflict"] += 1
            if budget_hit:
                summary["budget_exceeded"] += 1
            continue
        kind = update_kind(row["version"], chosen.version)
        breaking = kind == "major" or bool(plan["downgrades"])
        rows.append({**base, "status": "update_available",
                     "latest_version": latest.version,
                     "target_version": chosen.version,
                     "update_kind": kind,
                     "breaking": breaking,
                     "fallback_from_latest":
                         latest.version if skipped else None,
                     "skipped_versions": skipped,
                     "dependency_plan": plan["selected"],
                     "dependency_plan_packages":
                         plan["selected_packages"],
                     "install_order": plan["install_order"],
                     "install_order_packages":
                         plan["install_order_packages"],
                     "dependency_changes":
                         plan["dependency_changes"],
                     "downgrades": plan["downgrades"],
                     "budget_exceeded": False,
                     "notes": chosen.notes,
                     "action": "手动取得新包后 install-local/替换清单，"
                               "技能须重新 enable；平台不自动更新"})
        summary["update_available"] += 1
        if plan["downgrades"]:
            summary["downgrade"] += 1
    # 清单里有、本地未装的包（可考虑安装，只列不装）；已装
    # 清单降级时未装状态未知，标注 unknown 不冒充新包。
    new_packages = []
    for key in sorted(by_key):
        if key in installed_index:
            continue
        candidates = by_key[key]
        latest = candidates[0]
        chosen, plan, skipped = try_candidates(candidates)
        new_packages.append({
            "kind": key[0], "name": key[1],
            "latest_version": latest.version,
            "target_version": chosen.version if chosen else None,
            "fallback_from_latest":
                latest.version if chosen and skipped else None,
            "skipped_versions": skipped,
            "platform_compatible": any(
                pkg.platform.satisfied_by(platform_version)
                for pkg in candidates),
            "dependency_status":
                "resolved" if chosen else (
                    "budget_exceeded" if any(
                        item["reason"] == "budget_exceeded"
                        for item in skipped)
                    else "dependency_conflict" if any(
                        item["reason"] == "dependency_conflict"
                        for item in skipped)
                    else "incompatible_platform"),
            "dependency_plan": plan["selected"] if chosen else {},
            "downgrades": plan["downgrades"] if chosen else [],
            "breaking": bool(plan and plan["downgrades"]),
            "installed_status":
                "unknown_inventory_degraded" if degraded
                else "not_installed",
            "notes": (chosen or latest).notes})
    return {"platform_version": platform_version, "packages": rows,
            "new_packages": new_packages,
            "new_packages_unknown": degraded,
            "summary": summary,
            "resolve_nodes_used": MAX_CHECK_UPDATES_NODES - budget[0],
            "auto_update": False, **degradation}


# ------------------------------------------------------------ 兼容矩阵
def compatibility_matrix(
        inventory: list[dict],
        packages: tuple[ManifestPackage, ...] = (), *,
        platform_version: str = __version__,
        inventory_errors: Any = (),
        usage_errors: Any = None) -> dict:
    """兼容性矩阵：已装依赖逐格判定 + 清单版本平台兼容。

    已装索引与依赖引用按 (kind, name)（依赖默认 plugin）；
    清单最新版不兼容时标注次高平台兼容版为 effective；
    已装清单降级时缺失依赖标 unknown 不冒充 missing。
    """
    parse_version(platform_version)
    installed = _installed_index(inventory)
    degradation = _degradation_fields(inventory_errors, usage_errors)
    degraded = bool(degradation["inventory_errors"])
    cells = []
    for key in sorted(installed):
        row = installed[key]
        for dep in _row_dependencies(row):
            dep_key = (dep.kind or "plugin", dep.name)
            target = installed.get(dep_key)
            if target is None:
                status = "unknown" if degraded else "missing"
            elif dep.constraint.min_version and compare_versions(
                    target["version"],
                    dep.constraint.min_version) < 0:
                status = "too_old"
            elif dep.constraint.max_version_exclusive \
                    and compare_versions(
                        target["version"],
                        dep.constraint.max_version_exclusive) >= 0:
                status = "too_new"
            else:
                status = "ok"
            cells.append({
                "package": f"{key[0]}:{key[1]}",
                "depends_on": dep.name,
                "depends_on_kind": dep_key[0],
                "depends_on_package": f"{dep_key[0]}:{dep_key[1]}",
                "constraint": dep.constraint.describe(),
                "installed_version":
                    target["version"] if target else None,
                "status": status})
    platform_cells = []
    by_key: dict[tuple[str, str], list[ManifestPackage]] = {}
    for pkg in packages:
        by_key.setdefault((pkg.kind, pkg.name), []).append(pkg)
    for key in sorted(by_key):
        candidates = sorted(
            by_key[key], key=lambda p: parse_version(p.version),
            reverse=True)
        latest = candidates[0]
        effective = next(
            (pkg for pkg in candidates
             if pkg.platform.satisfied_by(platform_version)), None)
        current = installed.get(key)
        platform_cells.append({
            "package": f"{key[0]}:{key[1]}",
            "kind": key[0], "name": key[1],
            "version": latest.version,
            "latest_version": latest.version,
            "effective_version":
                effective.version if effective else None,
            "fallback_from_latest":
                latest.version
                if effective and effective is not latest else None,
            "installed_version":
                current["version"] if current else None,
            "downgrade": bool(current) and compare_versions(
                (effective or latest).version,
                current["version"]) < 0,
            "platform_constraint": latest.platform.describe(),
            "effective_platform_constraint":
                effective.platform.describe() if effective else None,
            "platform_version": platform_version,
            "latest_status": "ok" if latest.platform.satisfied_by(
                platform_version) else "incompatible",
            "status": "ok" if effective else "incompatible"})
    bad = sum(1 for cell in cells
              if cell["status"] not in ("ok", "unknown")) + sum(
        1 for cell in platform_cells if cell["status"] != "ok")
    unknown = sum(1 for cell in cells if cell["status"] == "unknown")
    return {"platform_version": platform_version,
            "dependency_cells": cells,
            "platform_cells": platform_cells,
            "incompatible_count": bad,
            "unknown_count": unknown,
            "compatible": bad == 0 and unknown == 0,
            **degradation}


# ------------------------------------------------------------ 使用统计
def _collect_plugin_usage(data_dir: Path) -> tuple[dict, str | None, int]:
    """插件用量聚合：严格 JSON 单 fd 限长读，坏名丢弃计数。

    重复键/NaN/超大整数/符号链接一律降级为 error，不崩溃；
    包名不过 _NAME_RE 的条目丢弃（防终端注入与伪造用量）。
    """
    path = data_dir / USAGE_FILENAME
    if not os.path.lexists(path):
        return {}, None, 0
    try:
        raw = _loads_strict(
            _read_limited_bytes(path, MAX_USAGE_BYTES,
                                "plugin usage"),
            "plugin usage")
    except MarketplaceError as exc:
        return {}, str(exc)[:200], 0
    days = raw.get("days") if isinstance(raw, dict) else None
    if not isinstance(days, dict):
        return {}, "plugin usage file invalid", 0
    usage: dict[str, dict] = {}
    dropped = 0
    total_entries = 0
    for day_key in sorted(days, reverse=True)[:64]:
        day = days[day_key]
        if not isinstance(day, dict):
            continue
        for name, row in list(day.items())[:MAX_USAGE_ROWS]:
            total_entries += 1
            if total_entries > MAX_USAGE_ROWS:
                break
            if not isinstance(name, str) \
                    or not _NAME_RE.fullmatch(name) \
                    or not isinstance(row, dict):
                dropped += 1
                continue
            entry = usage.setdefault(name, {
                "calls": 0, "output_chars": 0, "failures": 0,
                "active_days": 0})
            entry["calls"] += _safe_int(row.get("calls"))
            entry["output_chars"] += _safe_int(
                row.get("output_chars"))
            entry["failures"] += _safe_int(row.get("failures"))
            entry["active_days"] += 1
    for entry in usage.values():
        entry["success_rate"] = _rate(
            entry["calls"] - entry["failures"], entry["calls"])
    return usage, None, dropped


def _collect_skill_usage(data_dir: Path) -> tuple[dict, str | None]:
    """技能运行统计：agent_tasks 只读 + 全套围栏，降级不崩溃。

    拒绝 symlink/reparse/非普通文件与超大库；progress
    handler 时间/步数预算防恶意库拖死；agent_tasks 须为
    真表（视图/临时对象冒充一律拒绝）。
    """
    db_path = data_dir / "agent_state.sqlite3"
    if not os.path.lexists(db_path):
        return {}, None
    try:
        info = os.lstat(db_path)
    except OSError:
        return {}, "agent_tasks unreadable"
    if stat_module.S_ISLNK(info.st_mode) or _is_reparse_point(info) \
            or not stat_module.S_ISREG(info.st_mode):
        return {}, "agent_tasks refused (not a regular file)"
    if info.st_size > MAX_USAGE_DB_BYTES:
        return {}, "agent_tasks refused (database too large)"
    deadline = time.monotonic() + USAGE_DB_TIME_BUDGET_SECONDS
    callbacks = [0]

    def progress() -> int:
        callbacks[0] += 1
        if callbacks[0] > USAGE_DB_MAX_PROGRESS_CALLBACKS \
                or time.monotonic() > deadline:
            return 1  # 中止查询，sqlite 抛 interrupted
        return 0

    try:
        uri = db_path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True,
                                     timeout=2)) as conn:
            conn.set_progress_handler(
                progress, USAGE_DB_PROGRESS_INTERVAL)
            shadow = conn.execute(
                "SELECT type FROM sqlite_temp_master "
                "WHERE name = 'agent_tasks'").fetchone()
            row = conn.execute(
                "SELECT type FROM sqlite_master "
                "WHERE name = 'agent_tasks'").fetchone()
            if shadow is not None or row is None \
                    or row[0] != "table":
                return {}, "agent_tasks refused (not a table)"
            rows = conn.execute(
                "SELECT tool_id, status FROM agent_tasks "
                "WHERE tool_id LIKE 'skill:%' LIMIT ?",
                (MAX_USAGE_ROWS,)).fetchall()
    except (sqlite3.Error, ValueError, OSError) as exc:
        return {}, type(exc).__name__
    usage: dict[str, dict] = {}
    for tool_id, status in rows:
        if not isinstance(tool_id, str) \
                or not tool_id.startswith("skill:"):
            continue
        name = tool_id.split(":", 1)[1]
        if not _NAME_RE.fullmatch(name):
            continue
        entry = usage.setdefault(name, {"runs": 0, "successes": 0})
        entry["runs"] += 1
        if status == "completed":
            entry["successes"] += 1
    for entry in usage.values():
        entry["success_rate"] = _rate(entry["successes"], entry["runs"])
        entry["needs_optimization"] = bool(
            entry["runs"] >= 2 and entry["success_rate"] is not None
            and entry["success_rate"] < 0.6)
    return usage, None


def collect_usage(*, data_dir: Path) -> dict:
    """本地使用统计：插件用量聚合 + 技能运行（只读，降级标注）。"""
    data_dir = Path(data_dir)
    plugin_usage, plugin_error, dropped = _collect_plugin_usage(
        data_dir)
    skill_usage, skill_error = _collect_skill_usage(data_dir)
    errors = {"plugins": plugin_error, "skills": skill_error}
    return {"plugins": plugin_usage, "skills": skill_usage,
            "errors": errors,
            "usage_errors": _normalize_errors(errors),
            "dropped_plugin_names": dropped}


def _safe_int(value: Any) -> int:
    if type(value) is int and 0 <= value <= 10**12:
        return value
    return 0


def _rate(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(max(0, numerator) / denominator, 4)


# ------------------------------------------------------------ 推荐
def recommend(inventory: list[dict], usage: dict, *,
              updates: dict | None = None, query: str = "",
              limit: int = 5,
              inventory_errors: Any = ()) -> dict:
    """本地推荐（确定性打分，只推荐不启用/不安装）。

    信号：评分、分类亲和（常用包的分类）、未启用/未用过、
    有可用更新、查询词命中；待优化技能同类替代加分。
    elevated 包带 risk_level 与高风险提示，且不吃「未启用」
    加分（降权），启用动作要求显式审查。降级错误透传。
    """
    if type(limit) is not int or not 1 <= limit <= 20:
        raise MarketplaceError("recommend limit must be 1..20")
    if not isinstance(query, str) or len(query) > 200 \
            or _has_forbidden_text(query):
        raise MarketplaceError("recommend query invalid")
    if not isinstance(usage, dict):
        usage = {}
    plugin_usage = usage.get("plugins", {}) \
        if isinstance(usage.get("plugins", {}), dict) else {}
    skill_usage = usage.get("skills", {}) \
        if isinstance(usage.get("skills", {}), dict) else {}
    usage_errors = usage.get("usage_errors") \
        or usage.get("errors")
    merged_inventory_errors = _normalize_errors(inventory_errors) \
        or _normalize_errors((updates or {}).get("inventory_errors"))
    degradation = _degradation_fields(merged_inventory_errors,
                                      usage_errors)
    update_names = {
        (row.get("kind"), row.get("name")) for row in
        (updates or {}).get("packages", [])
        if isinstance(row, dict)
        and row.get("status") == "update_available"}
    rows = [row for row in inventory if isinstance(row, dict)
            and row.get("kind") in KINDS
            and isinstance(row.get("name"), str)
            and _NAME_RE.fullmatch(row["name"])]
    # 分类亲和：用过的包按调用量加权。
    affinity: dict[str, float] = {}
    for row in rows:
        used = _used_count(row, plugin_usage, skill_usage)
        if used:
            category = str(row.get("category") or "通用")
            affinity[category] = affinity.get(
                category, 0.0) + math.log1p(used)
    max_affinity = max(affinity.values(), default=0.0)
    struggling = {name for name, entry in skill_usage.items()
                  if isinstance(entry, dict)
                  and entry.get("needs_optimization")}
    struggling_categories = {
        str(row.get("category") or "通用") for row in rows
        if row["kind"] == "skill" and row["name"] in struggling}
    needle = query.strip().casefold()
    scored = []
    for row in rows:
        category = str(row.get("category") or "通用")
        title = str(row.get("title") or row["name"])
        description = str(row.get("description") or "")
        rating = row.get("rating")
        if isinstance(rating, bool) \
                or not isinstance(rating, (int, float)) \
                or not math.isfinite(rating):
            rating = 0.0
        rating = min(5.0, max(0.0, float(rating)))
        risk_level = row.get("risk_level") \
            if row.get("risk_level") in ("standard", "elevated") \
            else "standard"
        elevated = risk_level == "elevated"
        used = _used_count(row, plugin_usage, skill_usage)
        score = rating * 10.0
        reasons = [f"评分 {rating:.1f}"]
        if max_affinity and affinity.get(category):
            bonus = 20.0 * affinity[category] / max_affinity
            score += bonus
            reasons.append(f"常用分类「{category}」")
        if not row.get("enabled"):
            if elevated:
                # 高风险不吃未启用加分并降权，防顺手开启。
                score -= 4.0
                reasons.append("尚未启用（高风险，不加推荐分）")
            else:
                score += 8.0
                reasons.append("尚未启用，可显式开启试用")
        elif used == 0:
            score += 5.0
            reasons.append("已启用但还没用过")
        if (row["kind"], row["name"]) in update_names:
            score += 6.0
            reasons.append("离线清单有可用更新")
        if category in struggling_categories \
                and row["name"] not in struggling:
            score += 10.0
            reasons.append("同类技能成功率偏低，可作替代")
        if needle:
            haystack = " ".join([
                row["name"], title, category,
                description]).casefold()
            if needle in haystack:
                score += 25.0
                reasons.append(f"匹配「{query.strip()}」")
            else:
                continue
        if elevated:
            reasons.append(
                "高风险（elevated）：含内容读取类步骤，"
                "启用前须显式审查")
        scored.append({
            "kind": row["kind"], "name": row["name"],
            "title": title, "version": str(row.get("version") or ""),
            "category": category, "rating": rating,
            "enabled": bool(row.get("enabled")),
            "risk_level": risk_level,
            "used_count": used,
            "score": round(score, 2), "reasons": reasons,
            "action": _enable_hint(row, elevated)})
    scored.sort(key=lambda r: (-r["score"], r["kind"], r["name"]))
    return {"recommendations": scored[:limit],
            "based_on": {
                "plugin_usage_packages": len(plugin_usage),
                "skill_usage_packages": len(skill_usage),
                "category_affinity": {
                    key: round(value, 2)
                    for key, value in sorted(affinity.items())}},
            "auto_enable": False, **degradation}


def _used_count(row: dict, plugin_usage: dict,
                skill_usage: dict) -> int:
    source = plugin_usage if row.get("kind") == "plugin" \
        else skill_usage
    entry = source.get(row.get("name"), {})
    if not isinstance(entry, dict):
        return 0
    return _safe_int(entry.get("calls", entry.get("runs", 0)))


def _enable_hint(row: dict, elevated: bool = False) -> str:
    if row.get("enabled"):
        return "已启用，直接使用" + (
            "（高风险，留意内容读取范围）" if elevated else "")
    tool = "skills" if row.get("kind") == "skill" else "plugins"
    hint = f"显式启用：py tools\\{tool}.py enable {row['name']}"
    if elevated:
        hint += "（高风险：启用前须显式审查内容读取范围）"
    return hint


def sample_manifest(inventory: list[dict]) -> dict:
    """由已装清单生成离线清单样本（同版本，演示/模板用）。"""
    return {
        "manifest_version": 1,
        "generated_at": "",
        "packages": [{
            "kind": row["kind"], "name": row["name"],
            "version": row["version"],
            "dependencies": [
                {"kind": dep.get("kind") or "plugin",
                 "name": dep["name"],
                 "min_version": dep.get("min_version", ""),
                 "max_version_exclusive":
                     dep.get("max_version_exclusive", "")}
                for dep in row.get("dependencies") or []],
            "platform": {"min_version": "", "max_version_exclusive": ""},
            "notes": "样本：与已装同版本",
        } for row in inventory],
    }
