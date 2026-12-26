"""智能体技能系统：可复用技能包（本地 JSON 定义，全离线）。

技能 = 名称/描述/触发条件/步骤模板/所需能力/验收标准，存放在
仓库 skills/ 目录。加载时严格校验：能力必须在安全白名单内、步骤
工具必须是只读 allowlist、验收标准必填——技能包不能借机获得写/
交易/外部能力。执行走 CompositeAgentService（分解/审计/记忆），
每步仍经 ticket+审计+成本门控；真实模型接入后只替换匹配理解层。
"""
from __future__ import annotations

import json
import math
import re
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
                           "acceptance"}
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
    return Skill(name, title, description, triggers, capabilities,
                 parameters, tuple(steps), acceptance, source)


def load_skills(skills_dir: Path | None = None) -> dict[str, Skill]:
    """加载目录下全部 *.json 技能；坏文件整体拒绝，不静默跳过。"""
    directory = Path(skills_dir) if skills_dir else DEFAULT_SKILLS_DIR
    skills: dict[str, Skill] = {}
    if not directory.is_dir():
        return skills
    paths = sorted(directory.glob("*.json"))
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
