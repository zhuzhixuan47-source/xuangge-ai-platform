"""智能体技能系统：可复用技能包（本地 JSON 定义，全离线）。

技能 = 名称/描述/触发条件/步骤模板/所需能力/验收标准，存放在
仓库 skills/ 目录。加载时严格校验：能力必须在安全白名单内、步骤
工具必须是只读 allowlist、验收标准必填——技能包不能借机获得写/
交易/外部能力。执行走 CompositeAgentService（分解/审计/记忆），
每步仍经 ticket+审计+成本门控；真实模型接入后只替换匹配理解层。

技能市场雏形（本地）：skills/catalog.json 索引（分类/版本/评分，
与已装技能严格交叉校验）；tools/skills.py catalog|search|
install-local 本地包校验后入库。启用门（v0.5，R3 残余收尾）：
风险分级由步骤工具确定性派生（技能包不可自报降级）——含内容
读取工具（read_text/grep/doc.parse/data.analyze/read_test_result，
产出文件内容并可能沉淀记忆）为 elevated 高风险，默认禁用，
须显式 enable 才可匹配/执行；仅元数据工具（list/search/git/
system）的 standard 内置技能默认启用。install-local 新装技能
一律默认禁用。状态持久化 data/skill_state.json，损坏
fail-closed 全禁用；显式禁用优先于显式启用。
"""
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .readonly_agent_loop import READONLY_TOOL_IDS

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SKILLS_DIR = ROOT / "skills"
MAX_SKILL_BYTES = 64 * 1024
MAX_STEPS = 8
MAX_SKILL_FILES = 64
# 参数/模板放大上限：占位符可把短模板放大成巨型工具参数，
# 定义期限模板与占位符数、渲染期再限参数与输出总长。
MAX_PARAM_CHARS = 1000
MAX_ARGUMENT_STRING_CHARS = 2000   # 单步 arguments 字符串总长
MAX_PLACEHOLDERS_PER_VALUE = 16
MAX_PLACEHOLDERS_TOTAL = 64
MAX_RENDERED_VALUE_CHARS = 4000
MAX_RENDERED_TOTAL_CHARS = 8000
CATALOG_FILENAME = "catalog.json"     # 保留名：索引文件，不是技能包
STATE_FILENAME = "skill_state.json"   # data/ 下启用状态
MAX_CATALOG_BYTES = 256 * 1024
MAX_STATE_BYTES = 64 * 1024
MAX_CATALOG_ENTRIES = 256
MAX_STATE_ENTRIES = 256
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")

# 内容读取工具：产出文件内容（可能含敏感文本并沉淀记忆），
# 含此类步骤的技能定级 elevated，默认禁用须显式启用。
CONTENT_READING_TOOLS = frozenset({
    "project.read_text", "project.read_test_result",
    "project.grep_files", "doc.parse", "data.analyze",
})
RISK_STANDARD = "standard"
RISK_ELEVATED = "elevated"

# 技能可声明的能力白名单：只读与规划类，写/交易/电脑操作一律拒绝。
ALLOWED_CAPABILITIES = frozenset({
    "project.read", "memory.read", "task.summarize", "task.review",
})
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{2,63}")
_PLACEHOLDER_RE = re.compile(r"\{([a-z][a-z0-9_]*)\}")


class SkillError(ValueError):
    """技能定义或执行参数不合法（fail-closed）。"""


@dataclass(frozen=True)
class SkillStep:
    title: str
    tool_id: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Skill:
    name: str
    title: str
    description: str
    triggers: tuple[str, ...]
    capabilities: tuple[str, ...]
    parameters: dict[str, str]      # 参数名 -> 默认值
    steps: tuple[SkillStep, ...]
    acceptance: tuple[str, ...]
    source: str = ""
    category: str = "通用"
    version: str = "1.0.0"
    rating: float = 0.0

    @property
    def risk_level(self) -> str:
        """风险分级（派生，不可自报）：含内容读取步骤=elevated。"""
        if any(step.tool_id in CONTENT_READING_TOOLS
               for step in self.steps):
            return RISK_ELEVATED
        return RISK_STANDARD

    @property
    def default_enabled(self) -> bool:
        """无显式状态时的默认启用口径：高风险默认关。"""
        return self.risk_level == RISK_STANDARD

    def to_dict(self) -> dict:
        return {
            "name": self.name, "title": self.title,
            "description": self.description,
            "triggers": list(self.triggers),
            "capabilities": list(self.capabilities),
            "parameters": dict(self.parameters),
            "steps": [{"title": s.title, "tool_id": s.tool_id,
                       "arguments": dict(s.arguments)}
                      for s in self.steps],
            "acceptance": list(self.acceptance),
            "source": self.source,
            "category": self.category,
            "version": self.version,
            "rating": self.rating,
            "risk_level": self.risk_level,
            "default_enabled": self.default_enabled,
        }


def _require_str(data: dict, key: str, *, max_len: int = 500) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() \
            or len(value) > max_len:
        raise SkillError(f"skill field {key!r} must be non-empty text")
    return value.strip()


def _require_str_list(data: dict, key: str, *, max_items: int = 16,
                      max_len: int = 200) -> tuple[str, ...]:
    value = data.get(key)
    if not isinstance(value, list) or not value \
            or len(value) > max_items or any(
                not isinstance(v, str) or not v.strip()
                or len(v) > max_len for v in value):
        raise SkillError(f"skill field {key!r} must be a text list")
    return tuple(v.strip() for v in value)


def parse_skill(data: Any, *, source: str = "") -> Skill:
    """校验并构造技能；任何越界声明直接拒绝（不降级执行）。"""
    if not isinstance(data, dict):
        raise SkillError("skill definition must be a JSON object")
    unknown = set(data) - {"name", "title", "description", "triggers",
                           "capabilities", "parameters", "steps",
                           "acceptance", "category", "version",
                           "rating"}
    if unknown:
        # e.g. a planted "enabled": false must not be silently
        # ignored while the skill auto-loads anyway.
        raise SkillError(f"skill has unknown fields: {sorted(unknown)}")
    name = _require_str(data, "name", max_len=64)
    if not _NAME_RE.fullmatch(name):
        raise SkillError(f"invalid skill name {name!r}")
    title = _require_str(data, "title", max_len=80)
    description = _require_str(data, "description")
    triggers = _require_str_list(data, "triggers")
    if any(len(t) < 2 for t in triggers):
        raise SkillError("skill triggers must be at least 2 chars")
    capabilities = _require_str_list(data, "capabilities", max_items=8)
    denied = set(capabilities) - ALLOWED_CAPABILITIES
    if denied:
        raise SkillError(
            f"skill {name} declares denied capabilities: "
            f"{sorted(denied)} (write/trading/external never allowed)")
    acceptance = _require_str_list(data, "acceptance")
    raw_params = data.get("parameters", {})
    if not isinstance(raw_params, dict) or len(raw_params) > 8 or any(
            not isinstance(k, str) or not _NAME_RE.fullmatch(k)
            or not isinstance(v, str) or len(v) > 300
            for k, v in raw_params.items()):
        raise SkillError(f"skill {name} parameters invalid")
    parameters = dict(raw_params)
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps \
            or len(raw_steps) > MAX_STEPS:
        raise SkillError(f"skill {name} steps must be 1..{MAX_STEPS}")
    steps = []
    placeholders_total = 0
    for raw in raw_steps:
        if not isinstance(raw, dict) or set(raw) - {
                "title", "tool_id", "arguments"}:
            raise SkillError(f"skill {name} step fields invalid")
        step_title = _require_str(raw, "title", max_len=120)
        tool_id = _require_str(raw, "tool_id", max_len=80)
        if tool_id not in READONLY_TOOL_IDS:
            raise SkillError(
                f"skill {name} step tool {tool_id!r} not in readonly "
                "allowlist")
        arguments = raw.get("arguments", {})
        if not isinstance(arguments, dict) or len(arguments) > 8 or any(
                not isinstance(k, str) or not 1 <= len(k) <= 64
                or not isinstance(v, (str, int, float, bool))
                or (type(v) is float and not math.isfinite(v))
                for k, v in arguments.items()):
            raise SkillError(f"skill {name} step arguments invalid")
        if sum(len(v) for v in arguments.values()
               if isinstance(v, str)) > MAX_ARGUMENT_STRING_CHARS:
            raise SkillError(
                f"skill {name} step arguments text exceeds limit")
        for value in arguments.values():
            if isinstance(value, str):
                placeholders = _PLACEHOLDER_RE.findall(value)
                if len(placeholders) > MAX_PLACEHOLDERS_PER_VALUE:
                    raise SkillError(
                        f"skill {name} too many placeholders in "
                        "one argument")
                placeholders_total += len(placeholders)
                if placeholders_total > MAX_PLACEHOLDERS_TOTAL:
                    raise SkillError(
                        f"skill {name} too many placeholders total")
                for placeholder in placeholders:
                    if placeholder not in parameters:
                        raise SkillError(
                            f"skill {name} uses undeclared parameter "
                            f"{{{placeholder}}}")
        steps.append(SkillStep(step_title, tool_id, dict(arguments)))
    if "project.read" not in capabilities:
        raise SkillError(
            f"skill {name} must declare project.read for tool steps")
    category = data.get("category", "通用")
    if not isinstance(category, str) or not 1 <= len(category.strip()) <= 40 \
            or any(ord(ch) < 32 for ch in category):
        raise SkillError(f"skill {name} category invalid")
    version = data.get("version", "1.0.0")
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise SkillError(f"skill {name} version must be MAJOR.MINOR.PATCH")
    rating = data.get("rating", 0.0)
    if isinstance(rating, bool) or not isinstance(rating, (int, float)) \
            or not math.isfinite(rating) or not 0 <= rating <= 5:
        raise SkillError(f"skill {name} rating must be 0..5")
    return Skill(name, title, description, triggers, capabilities,
                 parameters, tuple(steps), acceptance, source,
                 category.strip(), version, float(rating))


def load_skills(skills_dir: Path | None = None) -> dict[str, Skill]:
    """加载目录下全部 *.json 技能；坏文件整体拒绝，不静默跳过。"""
    directory = Path(skills_dir) if skills_dir else DEFAULT_SKILLS_DIR
    skills: dict[str, Skill] = {}
    if not directory.is_dir():
        return skills
    paths = sorted(path for path in directory.glob("*.json")
                   if path.name != CATALOG_FILENAME)
    if len(paths) > MAX_SKILL_FILES:
        raise SkillError(
            f"too many skill files (>{MAX_SKILL_FILES})")
    for path in paths:
        if path.is_symlink():
            raise SkillError(f"skill file refused (symlink): {path.name}")
        if path.stat().st_size > MAX_SKILL_BYTES:
            raise SkillError(f"skill file too large: {path.name}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError,
                RecursionError) as exc:
            raise SkillError(
                f"skill file unreadable: {path.name}") from exc
        skill = parse_skill(data, source=path.name)
        if skill.name in skills:
            raise SkillError(f"duplicate skill name {skill.name}")
        skills[skill.name] = skill
    return skills


def match_skill(text: str,
                skills: dict[str, Skill]) -> Skill | None:
    """意图匹配：触发词命中数最高者胜；平局按名称确定性排序。"""
    lowered = (text or "").casefold()
    best: tuple[int, str, Skill] | None = None
    for skill in skills.values():
        hits = sum(1 for trigger in skill.triggers
                   if trigger.casefold() in lowered)
        if hits and (best is None or hits > best[0]
                     or (hits == best[0] and skill.name < best[1])):
            best = (hits, skill.name, skill)
    return best[2] if best else None


def render_arguments(skill: Skill, params: dict[str, str]) -> list[dict]:
    """合并默认参数并渲染每步参数模板；未知参数拒绝。

    参数须为文本且有长度上限（默认值同样复验，防绕过 parse_skill
    直接构造 Skill）；渲染输出限单值与总长，防占位符放大 DoS。
    """
    if not isinstance(params, dict) or any(
            not isinstance(k, str) for k in params):
        raise SkillError(f"parameters for {skill.name} must be an object")
    unknown = set(params) - set(skill.parameters)
    if unknown:
        raise SkillError(
            f"unknown parameters for {skill.name}: {sorted(unknown)}")
    merged = {**skill.parameters, **params}
    for key, value in merged.items():
        if not isinstance(value, str) or len(value) > MAX_PARAM_CHARS:
            raise SkillError(
                f"parameter {key!r} for {skill.name} must be text "
                f"(<= {MAX_PARAM_CHARS} chars)")
    rendered = []
    total_chars = 0
    for step in skill.steps:
        arguments = {}
        for key, value in step.arguments.items():
            if isinstance(value, str):
                if len(_PLACEHOLDER_RE.findall(value)) \
                        > MAX_PLACEHOLDERS_PER_VALUE:
                    raise SkillError(
                        f"skill {skill.name} too many placeholders "
                        "in one argument")
                try:
                    value = _PLACEHOLDER_RE.sub(
                        lambda m: merged[m.group(1)], value)
                except KeyError as exc:
                    raise SkillError(
                        f"skill {skill.name} uses undeclared "
                        f"parameter {{{exc.args[0]}}}") from None
                if len(value) > MAX_RENDERED_VALUE_CHARS:
                    raise SkillError(
                        f"skill {skill.name} rendered argument "
                        "exceeds size limit")
                total_chars += len(value)
                if total_chars > MAX_RENDERED_TOTAL_CHARS:
                    raise SkillError(
                        f"skill {skill.name} rendered arguments "
                        "exceed total size limit")
            arguments[key] = value
        rendered.append(arguments)
    return rendered


@dataclass(frozen=True)
class SkillRunResult:
    skill_name: str
    status: str                    # completed | failed
    verdict: str | None
    summary: str
    output: str
    audit_ids: tuple[str, ...]
    recalled_memories: int = 0
    review_id: str | None = None


class SkillRunner:
    """技能执行：逐步走复合任务服务（分解/审计/记忆），失败即停。"""

    def __init__(self, composite: Any, improvement: Any = None):
        self.composite = composite
        self.improvement = improvement

    def run(self, skill: Skill, *, task_id: str, goal: str,
            params: dict[str, str] | None = None) -> SkillRunResult:
        arguments_list = render_arguments(skill, params or {})
        outputs: list[str] = []
        audit_ids: list[str] = []
        recalled = 0
        verdict: str | None = None
        for index, (step, arguments) in enumerate(
                zip(skill.steps, arguments_list), start=1):
            result = self.composite.run_composite(
                task_id=f"{task_id}:step{index}",
                goal=f"技能「{skill.title}」步骤{index}：{step.title}"
                     f"（原始目标：{goal}）",
                tool_id=step.tool_id, arguments=arguments,
                executor_agent="engineering",
                tags=["skill", skill.name])
            recalled += len(result.recalled_memory_ids)
            if result.audit_id:
                audit_ids.append(result.audit_id)
            verdict = result.verdict
            outputs.append(
                f"## 步骤{index} {step.title}（{step.tool_id}）\n"
                f"{result.output}")
            if result.status != "completed":
                summary = (f"技能「{skill.title}」在步骤{index}"
                           f"（{step.title}）失败：{result.summary}")
                review_id = self._review(
                    skill, task_id, "failed", verdict, summary, goal,
                    recalled, index)
                return SkillRunResult(
                    skill.name, "failed", verdict, summary,
                    "\n\n".join(outputs), tuple(audit_ids), recalled,
                    review_id)
        acceptance = "；".join(skill.acceptance)
        summary = (f"技能「{skill.title}」{len(skill.steps)} 步全部完成，"
                   f"审计 {verdict}。验收标准：{acceptance}")
        review_id = self._review(
            skill, task_id, "completed", verdict, summary, goal,
            recalled, len(skill.steps))
        return SkillRunResult(
            skill.name, "completed", verdict, summary,
            "\n\n".join(outputs), tuple(audit_ids), recalled,
            review_id)

    def _review(self, skill, task_id, status, verdict, summary,
                goal, recalled, steps):
        if self.improvement is None:
            return None
        record = self.improvement.review(
            task_id=task_id, kind="skill", category=skill.name,
            status=status, verdict=verdict, summary=summary,
            goal=goal, recalled_memories=recalled, steps=steps)
        return record.review_id


# ------------------------------------------------------------ 技能目录
@dataclass(frozen=True)
class CatalogEntry:
    name: str
    title: str
    category: str
    version: str
    rating: float
    description: str
    triggers: tuple[str, ...]
    builtin: bool = True
    risk_level: str = RISK_STANDARD

    def to_dict(self) -> dict:
        return {"name": self.name, "title": self.title,
                "category": self.category, "version": self.version,
                "rating": self.rating,
                "description": self.description,
                "triggers": list(self.triggers),
                "builtin": self.builtin,
                "risk_level": self.risk_level,
                "default_enabled": self.risk_level == RISK_STANDARD}


def _entry_from_skill(skill: Skill, *, builtin: bool) -> CatalogEntry:
    return CatalogEntry(skill.name, skill.title, skill.category,
                        skill.version, skill.rating, skill.description,
                        skill.triggers, builtin, skill.risk_level)


def load_catalog(skills_dir: Path | None = None) -> tuple[CatalogEntry, ...]:
    """读 skills/catalog.json 索引并与已装技能严格交叉校验。

    索引缺失时由已装技能派生（builtin 按未记录安装处理）；
    索引存在时：条目字段白名单、名称不重复、每条必须对应已装
    技能且分类/版本/评分/标题一致、已装技能不得漏登——漂移
    直接报错，不静默展示过期索引（install-local 会维护索引）。
    """
    directory = Path(skills_dir) if skills_dir else DEFAULT_SKILLS_DIR
    skills = load_skills(directory)
    path = directory / CATALOG_FILENAME
    if not path.exists():
        return tuple(_entry_from_skill(skills[name], builtin=True)
                     for name in sorted(skills))
    if path.is_symlink() or path.stat().st_size > MAX_CATALOG_BYTES:
        raise SkillError("skill catalog refused (symlink or too large)")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError,
            RecursionError) as exc:
        raise SkillError("skill catalog unreadable") from exc
    if not isinstance(data, dict) or set(data) - {
            "catalog_version", "skills"} \
            or data.get("catalog_version") != 1 \
            or not isinstance(data.get("skills"), list) \
            or len(data["skills"]) > MAX_CATALOG_ENTRIES:
        raise SkillError("skill catalog structure invalid")
    entries: dict[str, CatalogEntry] = {}
    for raw in data["skills"]:
        if not isinstance(raw, dict) or set(raw) - {
                "name", "title", "category", "version", "rating",
                "description", "triggers", "builtin"}:
            raise SkillError("skill catalog entry fields invalid")
        name = raw.get("name")
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name) \
                or name in entries:
            raise SkillError("skill catalog entry name invalid/duplicate")
        skill = skills.get(name)
        if skill is None:
            raise SkillError(
                f"skill catalog entry {name} not installed (stale index)")
        builtin = raw.get("builtin", True)
        if not isinstance(builtin, bool):
            raise SkillError("skill catalog builtin flag invalid")
        entry = CatalogEntry(
            name, _require_str(raw, "title", max_len=80),
            _require_str(raw, "category", max_len=40),
            _require_str(raw, "version", max_len=32),
            raw.get("rating"), _require_str(raw, "description"),
            _require_str_list(raw, "triggers"), builtin)
        if isinstance(entry.rating, bool) \
                or not isinstance(entry.rating, (int, float)) \
                or not math.isfinite(entry.rating) \
                or not 0 <= entry.rating <= 5 \
                or not _VERSION_RE.fullmatch(entry.version):
            raise SkillError(f"skill catalog entry {name} metadata invalid")
        if (entry.title, entry.category, entry.version,
                float(entry.rating)) != (skill.title, skill.category,
                                         skill.version, skill.rating):
            raise SkillError(
                f"skill catalog entry {name} drifts from installed skill")
        entries[name] = CatalogEntry(
            entry.name, entry.title, entry.category, entry.version,
            float(entry.rating), entry.description, entry.triggers,
            entry.builtin, skill.risk_level)
    missing = sorted(set(skills) - set(entries))
    if missing:
        raise SkillError(
            f"installed skills missing from catalog: {missing}")
    return tuple(entries[name] for name in sorted(entries))


def search_catalog(query: str,
                   entries: tuple[CatalogEntry, ...]) -> tuple[CatalogEntry, ...]:
    """目录检索：名称/标题/分类/描述/触发词子串命中，命中多者靠前。"""
    needle = (query or "").strip().casefold()
    if not needle:
        return entries
    scored = []
    for entry in entries:
        haystacks = (entry.name, entry.title, entry.category,
                     entry.description, *entry.triggers)
        hits = sum(1 for text in haystacks
                   if needle in text.casefold())
        if hits:
            scored.append((-hits, -entry.rating, entry.name, entry))
    scored.sort(key=lambda item: item[:3])
    return tuple(item[3] for item in scored)


def _write_catalog(directory: Path, skills: dict[str, Skill],
                   installed: frozenset[str],
                   old_entries: tuple[CatalogEntry, ...] = ()) -> None:
    builtin_flags = {e.name: e.builtin for e in old_entries}
    entries = []
    for name in sorted(skills):
        entry = _entry_from_skill(
            skills[name],
            builtin=builtin_flags.get(name, name not in installed)
        ).to_dict()
        # risk_level/default_enabled 为派生字段，不落索引
        # （load_catalog 以已装技能为准派生，防索引谎报降级）。
        entry.pop("risk_level", None)
        entry.pop("default_enabled", None)
        entries.append(entry)
    payload = {"catalog_version": 1, "skills": entries}
    path = directory / CATALOG_FILENAME
    tmp = directory / f".catalog.json.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, path)


# ------------------------------------------------------------ 启用门
def load_skill_state(data_dir: Path) -> dict[str, frozenset[str]]:
    """读启用状态；缺失=空状态（内置默认启用），损坏=fail-closed 报错。

    状态三集合：installed（install-local 新装，默认禁用）、
    enabled（显式启用）、disabled（显式禁用，优先于 enabled）。
    """
    path = Path(data_dir) / STATE_FILENAME
    empty = {"installed": frozenset(), "enabled": frozenset(),
             "disabled": frozenset()}
    if not path.exists():
        return empty
    try:
        if path.is_symlink() or path.stat().st_size > MAX_STATE_BYTES:
            raise SkillError("skill state file refused")
        data = json.loads(path.read_text(encoding="utf-8"))
    except SkillError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError,
            RecursionError) as exc:
        raise SkillError("skill state file unreadable") from exc
    if not isinstance(data, dict) or set(data) - {
            "installed", "enabled", "disabled", "updated_at"}:
        raise SkillError("skill state file invalid")
    state = {}
    for key in ("installed", "enabled", "disabled"):
        value = data.get(key, [])
        if not isinstance(value, list) or len(value) > MAX_STATE_ENTRIES \
                or any(not isinstance(item, str)
                       or not _NAME_RE.fullmatch(item) for item in value):
            raise SkillError("skill state file invalid")
        state[key] = frozenset(value)
    return state


def _save_skill_state(data_dir: Path,
                      state: dict[str, frozenset[str]]) -> None:
    path = Path(data_dir) / STATE_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {key: sorted(state[key])
               for key in ("installed", "enabled", "disabled")}
    payload["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp = path.parent / f".{STATE_FILENAME}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(tmp, path)


def skill_enabled(name: str, state: dict[str, frozenset[str]],
                  skill: Skill | None = None) -> bool:
    """启用判定：显式禁用 > 显式启用 > 新装默认禁用 >
    高风险（elevated）默认禁用 > standard 内置默认启用。

    skill 须由调用方传入已校验技能对象以判定风险分级；
    未传时按旧口径（仅新装默认禁用），内部调用方一律传 skill。
    """
    if name in state["disabled"]:
        return False
    if name in state["enabled"]:
        return True
    if name in state["installed"]:
        return False
    if skill is not None and not skill.default_enabled:
        return False
    return True


def enabled_skills(skills_dir: Path | None = None, *,
                   data_dir: Path) -> dict[str, Skill]:
    """已启用技能（校验通过且启用门放行）；其余不可匹配/执行。"""
    skills = load_skills(skills_dir)
    state = load_skill_state(data_dir)
    return {name: skill for name, skill in skills.items()
            if skill_enabled(name, state, skill)}


def collect_skill_rows(skills_dir: Path | None = None, *,
                       data_dir: Path) -> dict:
    """仪表盘/控制台聚合：技能行+启用状态，坏包/坏状态降级报错。"""
    try:
        skills = load_skills(skills_dir)
        state = load_skill_state(data_dir)
    except SkillError as exc:
        return {"skills": [], "enabled_count": 0, "error": str(exc)}
    rows = []
    for name in sorted(skills):
        row = skills[name].to_dict()
        row["enabled"] = skill_enabled(name, state, skills[name])
        row["builtin"] = name not in state["installed"]
        rows.append(row)
    return {"skills": rows,
            "enabled_count": sum(1 for r in rows if r["enabled"]),
            "error": None}


def set_skill_enabled(name: str, enabled: bool, *,
                      skills_dir: Path | None = None,
                      data_dir: Path) -> Skill:
    """显式启用/禁用技能并持久化；未知技能拒绝。"""
    skills = load_skills(skills_dir)
    skill = skills.get(name)
    if skill is None:
        raise SkillError(f"unknown skill {name!r}")
    state = {key: set(value)
             for key, value in load_skill_state(data_dir).items()}
    if enabled:
        state["enabled"].add(name)
        state["disabled"].discard(name)
    else:
        state["disabled"].add(name)
        state["enabled"].discard(name)
    _save_skill_state(data_dir, {key: frozenset(value)
                                 for key, value in state.items()})
    return skill


def install_local_skill(source: Path, *,
                        skills_dir: Path | None = None,
                        data_dir: Path) -> Skill:
    """本地技能包校验后入库：默认禁用，须显式 enable 才可用。

    源文件须为普通文件（拒符号链接/超大），parse_skill 全校验
    （能力白名单/只读工具/验收必填不变，越权直接拒绝不入库）；
    同名已装拒绝覆盖。入库后更新启用状态（installed）与
    catalog 索引；任一步失败回滚已写技能文件。
    """
    directory = Path(skills_dir) if skills_dir else DEFAULT_SKILLS_DIR
    source = Path(source)
    if source.is_symlink() or not source.is_file():
        raise SkillError("skill package must be a regular file")
    if source.stat().st_size > MAX_SKILL_BYTES:
        raise SkillError("skill package too large")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError,
            RecursionError) as exc:
        raise SkillError("skill package unreadable") from exc
    skill = parse_skill(data, source=source.name)
    existing = load_skills(directory)
    if skill.name in existing:
        raise SkillError(
            f"skill {skill.name} already installed; refusing overwrite")
    state = {key: set(value)
             for key, value in load_skill_state(data_dir).items()}
    try:
        old_entries = load_catalog(directory)
    except SkillError:
        old_entries = ()  # 索引漂移时安装顺带重建索引自愈
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / f"{skill.name}.json"
    canonical = {key: value for key, value in data.items()}
    try:
        with open(dest, "x", encoding="utf-8") as stream:
            stream.write(json.dumps(canonical, ensure_ascii=False,
                                    indent=2) + "\n")
    except FileExistsError as exc:
        raise SkillError(
            f"skill file {dest.name} already exists") from exc
    try:
        state["installed"].add(skill.name)
        state["enabled"].discard(skill.name)   # 新装默认禁用
        state["disabled"].discard(skill.name)
        frozen = {key: frozenset(value) for key, value in state.items()}
        _save_skill_state(data_dir, frozen)
        _write_catalog(directory, load_skills(directory),
                       frozen["installed"], old_entries)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return skill
