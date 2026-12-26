"""智能体自主任务循环：目标驱动多步推进（全离线、Mock 规划器）。

目标 = 描述 + 验收标准 + 预算上限（步数与模拟成本）。自主循环：
分解为子任务 -> 逐个执行 -> 每步评估 -> 决定下一步
（continue 继续 / adjust 调整重试 / complete 完成 / fail 失败上报）。
步数与成本预算为硬上限：超限自动停并上报，绝不无界循环。
终身预算（v0.5，R3 残余收尾）：单次运行预算之外另有跨运行累计
上限（步数与成本，默认单次预算的 10 倍、硬顶 500 步 / 50 USD），
累计用量以 goal_steps 全历史为准，重跑不重置；终身预算耗尽后
拒绝再跑，须显式调高终身预算（tools/goals.py run
--lifetime-max-steps/--lifetime-max-cost）才可继续，防失败目标
被无限重跑烧预算。
完成判定由审计员复核验收标准（标记须出现在产出中、全部步骤
成功、审计记录齐全），验收失败不标记完成。

执行走注入的 step executor（生产路径为 AgentChatService 对话/
复合任务服务：ticket/审计/成本门控不变，写意图仍被拦截）；
本模块不联网、不启动 Listener/SCM、不降低任何安全门槛。
目标/步骤/循环审计落 data/agent_state.sqlite3，记忆沉淀走
AgentMemoryStore（可选注入）。

R4 安全审计修复：终身预算迁移只回填 NULL 列、非法旧行值
clamp/fail-closed 隔离不打崩全库；单步成本记账封顶为剩余
额度、非法成本按全额记账并停机；执行前先落 intent 步记录
（崩溃/自检异常也计数）执行后更新该行，运行租约+状态条件
防 recover 后活 runner 覆盖；DB 行读时校验（预算 clamp 硬顶、
status 白名单、计数非负有限，非法成本行按全额累计）；同
title+description 克隆共享终身额度（取家族最小上限，耗尽
后拒绝新建克隆），另有全局目标数/步数/成本上限；executor
回报实际步单位（如技能多步）按实计量。
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

from .agent_autonomy import (
    DEFAULT_SIMILARITY_THRESHOLD, ExperienceTemplateStore,
    GoalPlan, HierarchicalGoalPlanner, StepSelfChecker,
    apply_strategy)
from .observability import AlertStore

GOAL_PENDING = "pending"
GOAL_RUNNING = "running"
GOAL_COMPLETED = "completed"
GOAL_FAILED = "failed"
GOAL_BUDGET_EXCEEDED = "budget_exceeded"
GOAL_ACCEPTANCE_FAILED = "acceptance_failed"
GOAL_TERMINAL = frozenset({GOAL_COMPLETED})
# 可再次 run 的状态（失败/超限/验收失败可调整预算或描述后重跑，
# 已完成不可重跑，防止重复执行与重复沉淀）。
GOAL_RERUNNABLE = frozenset({GOAL_PENDING, GOAL_FAILED,
                             GOAL_BUDGET_EXCEEDED,
                             GOAL_ACCEPTANCE_FAILED})

MAX_STEPS_HARD_CAP = 50          # 单次步数预算硬顶，防失控循环
MAX_COST_HARD_CAP = Decimal("5")  # 单次模拟成本预算硬顶（USD）
STEP_COST_FLOOR = Decimal("0.0005")  # 每步最低模拟记账，预算必收敛
# 终身预算：跨运行累计硬顶与默认倍数（默认 = 单次预算 × 10，
# 不超过硬顶）。显式设置同样受硬顶约束，调高须人工显式操作。
LIFETIME_MAX_STEPS_HARD_CAP = 500
LIFETIME_MAX_COST_HARD_CAP = Decimal("50")
LIFETIME_BUDGET_MULTIPLIER = 10
# 全局上限：克隆/多目标不能绕过总量（创建与运行双检）。
MAX_TOTAL_GOALS = 1000
GLOBAL_MAX_STEPS = 10_000
GLOBAL_MAX_COST_USD = Decimal("500")
MAX_STEP_UNITS = 100        # executor 单步回报步单位上限
MAX_ACCEPTANCE_CHARS = 200  # 单条验收标准长度上限
MAX_STEPS_QUERY = 1000      # steps/audit 查询默认限量
GOAL_STATUSES = frozenset({
    GOAL_PENDING, GOAL_RUNNING, GOAL_COMPLETED, GOAL_FAILED,
    GOAL_BUDGET_EXCEEDED, GOAL_ACCEPTANCE_FAILED})
# 状态机：completed 为终态不可复活；running 不可回 pending。
_GOAL_TRANSITIONS = {
    GOAL_PENDING: GOAL_STATUSES,
    GOAL_RUNNING: GOAL_STATUSES - {GOAL_PENDING},
    GOAL_FAILED: GOAL_STATUSES - {GOAL_COMPLETED},
    GOAL_BUDGET_EXCEEDED: GOAL_STATUSES - {GOAL_COMPLETED},
    GOAL_ACCEPTANCE_FAILED: GOAL_STATUSES - {GOAL_COMPLETED},
    GOAL_COMPLETED: frozenset({GOAL_COMPLETED}),
}
_BIDI_CHARS = frozenset(
    "‪‫‬‭‮⁦⁧⁨⁩‎‏؜﻿")


def _has_forbidden_text(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch in _BIDI_CHARS
               for ch in value)

_SPLIT_RE = re.compile(r"[；;。\n]|，然后|然后|接着|之后|最后|并且|同时")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class GoalError(ValueError):
    pass


@dataclass(frozen=True)
class Goal:
    goal_id: str
    title: str
    description: str
    acceptance: tuple[str, ...]
    max_steps: int
    max_cost_usd: str
    # 终身预算（跨运行累计上限）；0/"0" 表示未显式设置，
    # 由 default_lifetime_budget 按单次预算派生（旧行兼容）。
    lifetime_max_steps: int = 0
    lifetime_max_cost_usd: str = "0"
    status: str = GOAL_PENDING
    steps_used: int = 0
    cost_used_usd: str = "0"
    verdict: str | None = None
    summary: str = ""
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict:
        return {
            "goal_id": self.goal_id, "title": self.title,
            "description": self.description,
            "acceptance": list(self.acceptance),
            "max_steps": self.max_steps,
            "max_cost_usd": self.max_cost_usd,
            "lifetime_max_steps": self.lifetime_max_steps,
            "lifetime_max_cost_usd": self.lifetime_max_cost_usd,
            "status": self.status, "steps_used": self.steps_used,
            "cost_used_usd": self.cost_used_usd,
            "verdict": self.verdict, "summary": self.summary,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class StepResult:
    """单步执行结果（executor 返回）。cost 为模拟记账 USD。

    step_units 为实际消耗步单位：目标步命中多步技能时
    executor 须回报技能实际步数，预算按实计量（默认 1）。
    """
    status: str                 # completed | failed | blocked...
    output: str = ""
    summary: str = ""
    audit_id: str | None = None
    cost_usd: str | None = None
    step_units: int = 1


@dataclass(frozen=True)
class GoalRunResult:
    goal_id: str
    status: str
    verdict: str | None
    steps_used: int
    cost_used_usd: str
    decisions: tuple[str, ...]
    summary: str
    stored_memory_id: str | None = None
    review_id: str | None = None
    plan_source: str = "decomposed"
    reused_from: str | None = None
    template_id: str | None = None
    self_check_scores: tuple[float, ...] = ()
    # 终身预算口径：本次运行结束后的跨运行累计用量与上限。
    lifetime_steps_used: int = 0
    lifetime_cost_used_usd: str = "0"
    lifetime_max_steps: int = 0
    lifetime_max_cost_usd: str = "0"

    def to_dict(self) -> dict:
        return {
            "goal_id": self.goal_id, "status": self.status,
            "verdict": self.verdict, "steps_used": self.steps_used,
            "cost_used_usd": self.cost_used_usd,
            "decisions": list(self.decisions),
            "summary": self.summary,
            "stored_memory_id": self.stored_memory_id,
            "review_id": self.review_id,
            "plan_source": self.plan_source,
            "reused_from": self.reused_from,
            "template_id": self.template_id,
            "self_check_scores": list(self.self_check_scores),
            "lifetime_steps_used": self.lifetime_steps_used,
            "lifetime_cost_used_usd": self.lifetime_cost_used_usd,
            "lifetime_max_steps": self.lifetime_max_steps,
            "lifetime_max_cost_usd": self.lifetime_max_cost_usd,
        }


def _parse_decimal(value: Any) -> Decimal | None:
    """解析有限 Decimal；bool/非法/NaN/Infinity 返回 None。"""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _clamp_int(value: Any, *, minimum: int, maximum: int,
               fallback: int) -> int:
    """DB 行整数净化：非法 fail-closed fallback，超界 clamp。"""
    if isinstance(value, bool):
        return fallback
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return fallback
    if isinstance(value, float) and not value.is_integer():
        return fallback
    if isinstance(value, str) and value.strip() != str(number):
        return fallback
    return max(minimum, min(maximum, number))


def _clamp_cost(value: Any, *, maximum: Decimal,
                fallback: Decimal) -> Decimal:
    """DB 行成本净化：非法/非正 fail-closed fallback，超大 clamp。"""
    number = _parse_decimal(value)
    if number is None or number <= 0:
        return fallback
    return min(maximum, number)


def _validate_budget(max_steps: int, max_cost_usd: Any) -> Decimal:
    if not isinstance(max_steps, int) or isinstance(max_steps, bool) \
            or not 1 <= max_steps <= MAX_STEPS_HARD_CAP:
        raise GoalError(
            f"max_steps must be within [1, {MAX_STEPS_HARD_CAP}]")
    cost = _parse_decimal(max_cost_usd)
    if cost is None or cost <= 0 or cost > MAX_COST_HARD_CAP:
        raise GoalError(
            f"max_cost_usd must be within (0, {MAX_COST_HARD_CAP}]")
    return cost


def default_lifetime_budget(max_steps: int,
                            max_cost_usd: Any) -> tuple[int, Decimal]:
    """终身预算默认值：单次预算 × 倍数，不超过终身硬顶。

    入参自身先校验（非法步数/成本直接拒绝，不派生放大）。
    """
    cost = _validate_budget(max_steps, max_cost_usd)
    steps = min(LIFETIME_MAX_STEPS_HARD_CAP,
                max_steps * LIFETIME_BUDGET_MULTIPLIER)
    return steps, min(LIFETIME_MAX_COST_HARD_CAP,
                      cost * LIFETIME_BUDGET_MULTIPLIER)


def _validate_lifetime_budget(lifetime_max_steps: Any,
                              lifetime_max_cost_usd: Any,
                              *, max_steps: int,
                              max_cost_usd: Any) -> tuple[int, Decimal]:
    """校验/派生终身预算。None 表示按单次预算派生默认。

    显式值受终身硬顶约束；允许小于单次预算（终身先绑定，
    等价于更紧的累计上限），但必须为正。
    """
    default_steps, default_cost = default_lifetime_budget(
        max_steps, max_cost_usd)
    if lifetime_max_steps is None:
        steps = default_steps
    else:
        if not isinstance(lifetime_max_steps, int) \
                or isinstance(lifetime_max_steps, bool) \
                or not 1 <= lifetime_max_steps \
                <= LIFETIME_MAX_STEPS_HARD_CAP:
            raise GoalError(
                "lifetime_max_steps must be within "
                f"[1, {LIFETIME_MAX_STEPS_HARD_CAP}]")
        steps = lifetime_max_steps
    if lifetime_max_cost_usd is None:
        cost = default_cost
    else:
        parsed = _parse_decimal(lifetime_max_cost_usd)
        if parsed is None:
            raise GoalError("lifetime_max_cost_usd must be a number")
        cost = parsed
        if cost <= 0 or cost > LIFETIME_MAX_COST_HARD_CAP:
            raise GoalError(
                "lifetime_max_cost_usd must be within "
                f"(0, {LIFETIME_MAX_COST_HARD_CAP}]")
    return steps, cost


class GoalStore:
    """目标/步骤/循环审计持久化（与 agent_tasks 同库）。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS agent_goals (
                    goal_id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    acceptance_json TEXT NOT NULL,
                    max_steps INTEGER NOT NULL,
                    max_cost_usd TEXT NOT NULL,
                    lifetime_max_steps INTEGER,
                    lifetime_max_cost_usd TEXT,
                    status TEXT NOT NULL, steps_used INTEGER NOT NULL,
                    cost_used_usd TEXT NOT NULL, verdict TEXT,
                    summary TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS goal_steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    goal_id TEXT NOT NULL, step_index INTEGER NOT NULL,
                    attempt INTEGER NOT NULL, task TEXT NOT NULL,
                    status TEXT NOT NULL, decision TEXT NOT NULL,
                    summary TEXT NOT NULL, output_preview TEXT NOT NULL,
                    audit_id TEXT, cost_usd TEXT NOT NULL,
                    created_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS goal_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    goal_id TEXT NOT NULL, at TEXT NOT NULL,
                    event TEXT NOT NULL, detail TEXT NOT NULL);
            """)
            # 终身预算列迁移（旧库）：加列并按单次预算派生回填，
            # 只回填 NULL 列，绝不覆盖显式低上限；回填只写上限
            # 不改历史用量，累计用量以 goal_steps 为准。
            columns = {r[1] for r in db.execute(
                "PRAGMA table_info(agent_goals)")}
            for name, kind in (("lifetime_max_steps", "INTEGER"),
                               ("lifetime_max_cost_usd", "TEXT"),
                               ("run_lease", "TEXT")):
                if name not in columns:
                    db.execute(
                        f"ALTER TABLE agent_goals ADD COLUMN {name} {kind}")
            step_columns = {r[1] for r in db.execute(
                "PRAGMA table_info(goal_steps)")}
            if "units" not in step_columns:
                db.execute(
                    "ALTER TABLE goal_steps ADD COLUMN units "
                    "INTEGER NOT NULL DEFAULT 1")
            self._migrate_goal_rows(db)
            db.commit()

    @staticmethod
    def _migrate_goal_rows(db: sqlite3.Connection) -> None:
        """旧行净化：NULL 终身列派生回填，非法值 clamp/隔离。

        单行非法（NaN/Infinity/负数/超大/文本）不放大、不打崩
        全库：超大 clamp 到硬顶，非法/非正 fail-closed 到最小
        额度（1 步 / STEP_COST_FLOOR），显式合法低上限原样保留。
        """
        rows = db.execute(
            "SELECT goal_id, max_steps, max_cost_usd, "
            "lifetime_max_steps, lifetime_max_cost_usd, status, "
            "steps_used, cost_used_usd FROM agent_goals").fetchall()
        for (goal_id, max_steps, max_cost, lifetime_steps,
             lifetime_cost, status, steps_used, cost_used) in rows:
            clean_steps = _clamp_int(
                max_steps, minimum=1, maximum=MAX_STEPS_HARD_CAP,
                fallback=1)
            clean_cost = _clamp_cost(
                max_cost, maximum=MAX_COST_HARD_CAP,
                fallback=STEP_COST_FLOOR)
            derived_steps, derived_cost = default_lifetime_budget(
                clean_steps, clean_cost)
            clean_lifetime_steps = derived_steps \
                if lifetime_steps is None else _clamp_int(
                    lifetime_steps, minimum=1,
                    maximum=LIFETIME_MAX_STEPS_HARD_CAP, fallback=1)
            clean_lifetime_cost = derived_cost \
                if lifetime_cost is None else _clamp_cost(
                    lifetime_cost,
                    maximum=LIFETIME_MAX_COST_HARD_CAP,
                    fallback=STEP_COST_FLOOR)
            clean_status = status if status in GOAL_STATUSES \
                else GOAL_FAILED
            clean_used = _clamp_int(
                steps_used, minimum=0,
                maximum=LIFETIME_MAX_STEPS_HARD_CAP, fallback=0)
            parsed_used = _parse_decimal(cost_used)
            clean_cost_used = (
                LIFETIME_MAX_COST_HARD_CAP if parsed_used is None
                or parsed_used < 0
                else min(LIFETIME_MAX_COST_HARD_CAP, parsed_used))
            cleaned = (clean_steps, str(clean_cost),
                       clean_lifetime_steps,
                       str(clean_lifetime_cost), clean_status,
                       clean_used, str(clean_cost_used))
            raw = (max_steps, max_cost, lifetime_steps, lifetime_cost,
                   status, steps_used, cost_used)
            if cleaned == raw:
                continue  # 无变化不写，防覆盖并发 runner 状态
            db.execute(
                "UPDATE agent_goals SET max_steps=?, max_cost_usd=?, "
                "lifetime_max_steps=?, lifetime_max_cost_usd=?, "
                "status=?, steps_used=?, cost_used_usd=? "
                "WHERE goal_id=?",
                (*cleaned, goal_id))

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _row_goal(row: sqlite3.Row) -> Goal:
        """读行校验：预算 clamp 硬顶、status 白名单、计数净化。

        打开后被外部改坏的行同样不放大、不打崩：非法预算
        fail-closed 最小额度，非法 status 记 failed，非法
        cost_used 按终身硬顶全额计，坏验收 JSON 用不可能
        命中的标记使验收必失败。
        """
        keys = row.keys()
        max_steps = _clamp_int(
            row["max_steps"], minimum=1,
            maximum=MAX_STEPS_HARD_CAP, fallback=1)
        max_cost = _clamp_cost(
            row["max_cost_usd"], maximum=MAX_COST_HARD_CAP,
            fallback=STEP_COST_FLOOR)
        derived_steps, derived_cost = default_lifetime_budget(
            max_steps, max_cost)
        raw_lifetime_steps = row["lifetime_max_steps"] \
            if "lifetime_max_steps" in keys else None
        raw_lifetime_cost = row["lifetime_max_cost_usd"] \
            if "lifetime_max_cost_usd" in keys else None
        lifetime_steps = derived_steps if raw_lifetime_steps is None \
            else _clamp_int(
                raw_lifetime_steps, minimum=1,
                maximum=LIFETIME_MAX_STEPS_HARD_CAP, fallback=1)
        lifetime_cost = derived_cost if raw_lifetime_cost is None \
            else _clamp_cost(
                raw_lifetime_cost,
                maximum=LIFETIME_MAX_COST_HARD_CAP,
                fallback=STEP_COST_FLOOR)
        try:
            raw_acceptance = json.loads(row["acceptance_json"])
        except (TypeError, ValueError, RecursionError):
            raw_acceptance = None
        if isinstance(raw_acceptance, list) and raw_acceptance \
                and len(raw_acceptance) <= 20 and all(
                    isinstance(item, str) and item.strip()
                    and len(item) <= MAX_ACCEPTANCE_CHARS
                    and not _has_forbidden_text(item)
                    for item in raw_acceptance):
            acceptance = tuple(item.strip()
                               for item in raw_acceptance)
        else:
            acceptance = ("__invalid_acceptance__",)
        parsed_used = _parse_decimal(row["cost_used_usd"])
        cost_used = LIFETIME_MAX_COST_HARD_CAP \
            if parsed_used is None or parsed_used < 0 else min(
                LIFETIME_MAX_COST_HARD_CAP, parsed_used)
        status = row["status"] if row["status"] in GOAL_STATUSES \
            else GOAL_FAILED
        verdict = row["verdict"]
        return Goal(
            goal_id=str(row["goal_id"]),
            title=str(row["title"] or "")[:200],
            description=str(row["description"] or "")[:4000],
            acceptance=acceptance,
            max_steps=max_steps,
            max_cost_usd=str(max_cost),
            lifetime_max_steps=lifetime_steps,
            lifetime_max_cost_usd=str(lifetime_cost),
            status=status,
            steps_used=_clamp_int(
                row["steps_used"], minimum=0,
                maximum=LIFETIME_MAX_STEPS_HARD_CAP, fallback=0),
            cost_used_usd=str(cost_used),
            verdict=str(verdict)[:80] if verdict is not None else None,
            summary=str(row["summary"] or "")[:2000],
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""))

    @staticmethod
    def _family_key(title: str, description: str) -> str:
        normalize = lambda text: " ".join(  # noqa: E731
            str(text or "").casefold().split())
        return f"{normalize(title)}\x00{normalize(description)}"

    def _family_rows(self, db: sqlite3.Connection, title: str,
                     description: str) -> list[sqlite3.Row]:
        """同 title+description 家族行（克隆共享终身额度）。"""
        key = self._family_key(title, description)
        rows = db.execute(
            "SELECT * FROM agent_goals ORDER BY created_at, goal_id "
            "LIMIT ?", (MAX_TOTAL_GOALS + 1,)).fetchall()
        return [row for row in rows
                if self._family_key(row["title"],
                                    row["description"]) == key]

    @staticmethod
    def _steps_units_sql(where: str) -> str:
        # units 非法（文本/负数/超大）按 MAX_STEP_UNITS 全额计，
        # fail-closed 不跳过。
        return (
            "SELECT COALESCE(SUM(CASE WHEN typeof(units)='integer' "
            f"AND units BETWEEN 1 AND {MAX_STEP_UNITS} THEN units "
            f"ELSE {MAX_STEP_UNITS} END), 0) FROM goal_steps {where}")

    def _usage_for_ids(self, db: sqlite3.Connection,
                       goal_ids: list[str], *,
                       cost_cap_per_goal: Decimal) -> tuple[int, Decimal]:
        if not goal_ids:
            return 0, Decimal("0")
        placeholders = ",".join("?" for _ in goal_ids)
        steps = int(db.execute(
            self._steps_units_sql(f"WHERE goal_id IN ({placeholders})"),
            goal_ids).fetchone()[0])
        total = Decimal("0")
        for (raw_cost,) in db.execute(
                "SELECT cost_usd FROM goal_steps "
                f"WHERE goal_id IN ({placeholders})", goal_ids):
            value = _parse_decimal(raw_cost)
            if value is None or value < 0:
                # 非法成本行按全额（终身上限）累计，不跳过。
                total += cost_cap_per_goal
            else:
                total += min(value, cost_cap_per_goal)
        return steps, total

    def _global_usage(self, db: sqlite3.Connection
                      ) -> tuple[int, int, Decimal]:
        count = int(db.execute(
            "SELECT COUNT(*) FROM agent_goals").fetchone()[0])
        steps = int(db.execute(
            self._steps_units_sql("")).fetchone()[0])
        total = Decimal("0")
        for (raw_cost,) in db.execute(
                "SELECT cost_usd FROM goal_steps LIMIT ?",
                (GLOBAL_MAX_STEPS + 1,)):
            value = _parse_decimal(raw_cost)
            total += LIFETIME_MAX_COST_HARD_CAP \
                if value is None or value < 0 else min(
                    value, LIFETIME_MAX_COST_HARD_CAP)
            if total >= GLOBAL_MAX_COST_USD:
                break
        return count, steps, total

    def create(self, *, title: str, description: str,
               acceptance: list[str] | tuple[str, ...],
               max_steps: int = 10,
               max_cost_usd: Any = "0.10",
               lifetime_max_steps: int | None = None,
               lifetime_max_cost_usd: Any = None) -> Goal:
        if not isinstance(title, str) or not isinstance(description, str):
            raise GoalError("goal title/description must be text")
        title = title.strip()
        description = description.strip()
        if not title or len(title) > 200 \
                or _has_forbidden_text(title):
            raise GoalError("goal title must be 1..200 chars")
        if not description or len(description) > 4000 \
                or _has_forbidden_text(description):
            raise GoalError("goal description must be 1..4000 chars")
        if not isinstance(acceptance, (list, tuple)):
            raise GoalError("goal requires 1..20 acceptance criteria")
        criteria = tuple(a.strip() for a in acceptance
                         if isinstance(a, str) and a.strip())
        if not criteria or len(criteria) > 20 \
                or len(criteria) != len(acceptance) or any(
                    len(item) > MAX_ACCEPTANCE_CHARS
                    or _has_forbidden_text(item) for item in criteria):
            raise GoalError(
                "goal requires 1..20 acceptance criteria "
                f"(each <= {MAX_ACCEPTANCE_CHARS} chars)")
        cost = _validate_budget(max_steps, max_cost_usd)
        lifetime_steps, lifetime_cost = _validate_lifetime_budget(
            lifetime_max_steps, lifetime_max_cost_usd,
            max_steps=max_steps, max_cost_usd=cost)
        stamp = _now()
        goal = Goal(
            goal_id=f"goal-{uuid.uuid4().hex[:12]}", title=title,
            description=description, acceptance=criteria,
            max_steps=max_steps, max_cost_usd=str(cost),
            lifetime_max_steps=lifetime_steps,
            lifetime_max_cost_usd=str(lifetime_cost),
            created_at=stamp, updated_at=stamp)
        with closing(sqlite3.connect(
                self.db_path, isolation_level=None,
                timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            try:
                count, global_steps, global_cost = \
                    self._global_usage(db)
                if count >= MAX_TOTAL_GOALS:
                    raise GoalError(
                        f"global goal limit reached ({MAX_TOTAL_GOALS})")
                if global_steps >= GLOBAL_MAX_STEPS \
                        or global_cost >= GLOBAL_MAX_COST_USD:
                    raise GoalError(
                        "global step/cost budget exhausted "
                        f"({global_steps}/{GLOBAL_MAX_STEPS} steps, "
                        f"{global_cost}/{GLOBAL_MAX_COST_USD} USD)")
                family = [self._row_goal(row) for row in
                          self._family_rows(db, title, description)]
                if family:
                    # 克隆共享额度：家族用量已耗尽时拒绝新建，
                    # 指向既有目标；未耗尽可建但运行共享额度。
                    cap_steps = min(
                        [g.lifetime_max_steps for g in family]
                        + [lifetime_steps])
                    cap_cost = min(
                        [Decimal(g.lifetime_max_cost_usd)
                         for g in family] + [lifetime_cost])
                    used_steps, used_cost = self._usage_for_ids(
                        db, [g.goal_id for g in family],
                        cost_cap_per_goal=cap_cost)
                    if used_steps >= cap_steps \
                            or used_cost + STEP_COST_FLOOR > cap_cost:
                        raise GoalError(
                            "duplicate goal (same title+description) "
                            "shares the lifetime budget of existing "
                            f"goal {family[0].goal_id}, which is "
                            "exhausted; raise its lifetime budget "
                            "instead of cloning")
                db.execute(
                    "INSERT INTO agent_goals(goal_id,title,description,"
                    "acceptance_json,max_steps,max_cost_usd,"
                    "lifetime_max_steps,lifetime_max_cost_usd,status,"
                    "steps_used,cost_used_usd,verdict,summary,"
                    "created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (goal.goal_id, goal.title, goal.description,
                     json.dumps(list(criteria), ensure_ascii=False),
                     goal.max_steps, goal.max_cost_usd,
                     goal.lifetime_max_steps,
                     goal.lifetime_max_cost_usd,
                     goal.status, 0, "0", None, "", stamp, stamp))
                db.execute(
                    "INSERT INTO goal_audit(goal_id,at,event,detail) "
                    "VALUES (?,?,?,?)",
                    (goal.goal_id, stamp, "goal_created",
                     f"title={title[:120]} max_steps={max_steps} "
                     f"max_cost_usd={cost} "
                     f"lifetime_max_steps={lifetime_steps} "
                     f"lifetime_max_cost_usd={lifetime_cost}"
                     + (f" clone_of={family[0].goal_id} "
                        "shared_lifetime_budget"
                        if family else "")))
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return goal

    def get(self, goal_id: str) -> Goal | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT * FROM agent_goals WHERE goal_id=?",
                (goal_id,)).fetchone()
        return self._row_goal(row) if row else None

    def list(self, limit: int = 20) -> list[Goal]:
        if not 1 <= limit <= 100:
            raise GoalError("limit must be within [1, 100]")
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM agent_goals ORDER BY created_at DESC, "
                "goal_id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_goal(r) for r in rows]

    def update(self, goal_id: str, *, status: str | None = None,
               steps_used: int | None = None,
               cost_used_usd: str | None = None,
               verdict: str | None = None,
               summary: str | None = None,
               max_steps: int | None = None,
               max_cost_usd: Any = None,
               lifetime_max_steps: int | None = None,
               lifetime_max_cost_usd: Any = None,
               run_lease: str | None = None) -> Goal:
        """更新目标：状态机/计数/预算全校验，completed 不可复活。

        run_lease 传入时更新带租约+running 条件：目标已被
        recover 或被新 runner 接管时拒绝覆盖（防活 runner
        双跑互相覆盖），抛 GoalError。
        """
        with closing(sqlite3.connect(
                self.db_path, isolation_level=None,
                timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM agent_goals WHERE goal_id=?",
                    (goal_id,)).fetchone()
                if row is None:
                    raise GoalError(f"unknown goal {goal_id}")
                goal = self._row_goal(row)
                if run_lease is not None and (
                        goal.status != GOAL_RUNNING
                        or row["run_lease"] != run_lease):
                    raise GoalError(
                        f"goal {goal_id} run lease lost; "
                        "refusing to overwrite")
                if status is not None:
                    if status not in GOAL_STATUSES:
                        raise GoalError(f"invalid goal status {status!r}")
                    if status not in _GOAL_TRANSITIONS[goal.status]:
                        raise GoalError(
                            f"goal status transition {goal.status} -> "
                            f"{status} refused")
                if goal.status == GOAL_COMPLETED and any(
                        value is not None for value in (
                            steps_used, cost_used_usd, max_steps,
                            max_cost_usd, lifetime_max_steps,
                            lifetime_max_cost_usd)):
                    raise GoalError(
                        "completed goal is terminal; budget/count "
                        "changes refused")
                if steps_used is not None and (
                        not isinstance(steps_used, int)
                        or isinstance(steps_used, bool)
                        or not 0 <= steps_used
                        <= LIFETIME_MAX_STEPS_HARD_CAP):
                    raise GoalError("steps_used out of range")
                parsed_cost_used = None
                if cost_used_usd is not None:
                    parsed_cost_used = _parse_decimal(cost_used_usd)
                    if parsed_cost_used is None \
                            or parsed_cost_used < 0 \
                            or parsed_cost_used \
                            > LIFETIME_MAX_COST_HARD_CAP:
                        raise GoalError("cost_used_usd out of range")
                if verdict is not None and (
                        not isinstance(verdict, str)
                        or len(verdict) > 80
                        or _has_forbidden_text(verdict)):
                    raise GoalError("verdict invalid")
                if summary is not None and not isinstance(summary, str):
                    raise GoalError("summary must be text")
                if max_steps is not None or max_cost_usd is not None:
                    _validate_budget(
                        max_steps if max_steps is not None
                        else goal.max_steps,
                        max_cost_usd if max_cost_usd is not None
                        else goal.max_cost_usd)
                # 终身预算调整须显式给值；调单次预算不自动放大。
                lifetime_steps = lifetime_cost = None
                if lifetime_max_steps is not None \
                        or lifetime_max_cost_usd is not None:
                    lifetime_steps, lifetime_cost = \
                        _validate_lifetime_budget(
                            lifetime_max_steps
                            if lifetime_max_steps is not None
                            else goal.lifetime_max_steps,
                            lifetime_max_cost_usd
                            if lifetime_max_cost_usd is not None
                            else goal.lifetime_max_cost_usd,
                            max_steps=goal.max_steps,
                            max_cost_usd=goal.max_cost_usd)
                fields: dict[str, Any] = {"updated_at": _now()}
                if status is not None:
                    fields["status"] = status
                    if status != GOAL_RUNNING:
                        fields["run_lease"] = None
                if steps_used is not None:
                    fields["steps_used"] = steps_used
                if parsed_cost_used is not None:
                    fields["cost_used_usd"] = str(parsed_cost_used)
                if verdict is not None:
                    fields["verdict"] = verdict
                if summary is not None:
                    fields["summary"] = summary[:2000]
                if max_steps is not None:
                    fields["max_steps"] = max_steps
                if max_cost_usd is not None:
                    fields["max_cost_usd"] = str(
                        _parse_decimal(max_cost_usd))
                if lifetime_steps is not None:
                    fields["lifetime_max_steps"] = lifetime_steps
                if lifetime_cost is not None:
                    fields["lifetime_max_cost_usd"] = str(lifetime_cost)
                assignments = ", ".join(f"{k}=?" for k in fields)
                condition = "goal_id=? AND status=?"
                params: list[Any] = [*fields.values(), goal_id,
                                     row["status"]]
                if run_lease is not None:
                    condition += " AND run_lease=?"
                    params.append(run_lease)
                changed = db.execute(
                    f"UPDATE agent_goals SET {assignments} "
                    f"WHERE {condition}", params).rowcount
                if changed != 1:
                    raise GoalError(
                        f"goal {goal_id} changed concurrently; "
                        "update refused")
                db.commit()
            except BaseException:
                db.rollback()
                raise
        updated = self.get(goal_id)
        assert updated is not None
        return updated

    def claim_run(self, goal_id: str,
                  run_lease: str | None = None) -> bool:
        """Atomic claim: only one runner may move a rerunnable goal
        to running; concurrent runners lose and must not execute.

        同 title+description 家族已有 running 时同样拒绝
        （克隆共享额度防并发双跑）；claim 写入运行租约，
        finish/update 凭租约条件防覆盖。
        """
        lease = run_lease or uuid.uuid4().hex
        placeholders = ",".join("?" for _ in GOAL_RERUNNABLE)
        with closing(sqlite3.connect(
                self.db_path, isolation_level=None, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT title, description FROM agent_goals "
                    "WHERE goal_id=?", (goal_id,)).fetchone()
                if row is None:
                    db.commit()
                    return False
                family = self._family_rows(
                    db, row["title"], row["description"])
                if any(member["goal_id"] != goal_id
                       and member["status"] == GOAL_RUNNING
                       for member in family):
                    db.commit()
                    return False
                claimed = db.execute(
                    f"UPDATE agent_goals SET status=?, steps_used=0,"
                    f" cost_used_usd='0', verdict=NULL, summary='',"
                    f" run_lease=?, updated_at=? WHERE goal_id=?"
                    f" AND status IN ({placeholders})",
                    (GOAL_RUNNING, lease, _now(), goal_id,
                     *sorted(GOAL_RERUNNABLE))).rowcount
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return claimed == 1

    def cumulative_cost_usd(self, goal_id: str) -> str:
        """跨运行累计成本；非法成本行按终身上限全额计不跳过。"""
        goal = self.get(goal_id)
        cap = Decimal(goal.lifetime_max_cost_usd) if goal \
            else LIFETIME_MAX_COST_HARD_CAP
        with closing(self._connect()) as db:
            _steps, total = self._usage_for_ids(
                db, [goal_id], cost_cap_per_goal=cap)
        return str(total)

    def cumulative_steps(self, goal_id: str) -> int:
        """跨运行累计步单位（goal_steps 全历史，重跑不重置）。"""
        with closing(self._connect()) as db:
            steps, _cost = self._usage_for_ids(
                db, [goal_id],
                cost_cap_per_goal=LIFETIME_MAX_COST_HARD_CAP)
        return steps

    def family_lifetime(self, goal_id: str) -> dict:
        """克隆家族共享终身额度：用量为家族合计，上限取最小。

        返回 prior_steps/prior_cost 与有效上限 cap_steps/
        cap_cost 及家族 goal_id 列表。单目标时即自身口径。
        """
        goal = self.get(goal_id)
        if goal is None:
            raise GoalError(f"unknown goal {goal_id}")
        with closing(self._connect()) as db:
            family = [self._row_goal(row) for row in
                      self._family_rows(db, goal.title,
                                        goal.description)]
            if not any(g.goal_id == goal_id for g in family):
                family.append(goal)
            cap_steps = min(g.lifetime_max_steps for g in family)
            cap_cost = min(Decimal(g.lifetime_max_cost_usd)
                           for g in family)
            used_steps, used_cost = self._usage_for_ids(
                db, [g.goal_id for g in family],
                cost_cap_per_goal=cap_cost)
            _count, global_steps, global_cost = self._global_usage(db)
        return {
            "goal_ids": [g.goal_id for g in family],
            "cap_steps": cap_steps, "cap_cost": cap_cost,
            "used_steps": used_steps, "used_cost": used_cost,
            "global_steps": global_steps, "global_cost": global_cost,
        }

    def lifetime_usage(self, goal_id: str) -> dict:
        """终身预算用量/剩余/是否耗尽（克隆家族共享口径）。"""
        family = self.family_lifetime(goal_id)
        steps_used = family["used_steps"]
        cost_used = family["used_cost"]
        cap_steps = family["cap_steps"]
        cap_cost = family["cap_cost"]
        return {
            "goal_id": goal_id,
            "family_goal_ids": family["goal_ids"],
            "lifetime_steps_used": steps_used,
            "lifetime_max_steps": cap_steps,
            "lifetime_steps_remaining": max(0, cap_steps - steps_used),
            "lifetime_cost_used_usd": str(cost_used),
            "lifetime_max_cost_usd": str(cap_cost),
            "lifetime_cost_remaining_usd": str(
                max(Decimal("0"), cap_cost - cost_used)),
            "exhausted": steps_used >= cap_steps
            or cost_used + STEP_COST_FLOOR > cap_cost,
        }

    def begin_step(self, *, goal_id: str, step_index: int,
                   attempt: int, task: str) -> int:
        """执行前落 intent 步记录：崩溃也计数（步+floor 成本）。

        返回行 id，执行后以 finish_step 更新同一行。
        """
        with closing(self._connect()) as db:
            cursor = db.execute(
                "INSERT INTO goal_steps(goal_id,step_index,attempt,"
                "task,status,decision,summary,output_preview,audit_id,"
                "cost_usd,created_at,units) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (goal_id, step_index, attempt, str(task)[:1000],
                 "running", "intent", "", "", None,
                 str(STEP_COST_FLOOR), _now(), 1))
            db.commit()
            return int(cursor.lastrowid)

    def finish_step(self, row_id: int, *, status: str, decision: str,
                    summary: str, output: str,
                    audit_id: str | None, cost_usd: str,
                    units: int = 1) -> None:
        """更新 intent 行的执行结果与实际计量。"""
        if not isinstance(units, int) or isinstance(units, bool) \
                or not 1 <= units <= MAX_STEP_UNITS:
            raise GoalError("step units out of range")
        parsed = _parse_decimal(cost_usd)
        if parsed is None or parsed < 0 \
                or parsed > LIFETIME_MAX_COST_HARD_CAP:
            raise GoalError("step cost out of range")
        with closing(self._connect()) as db:
            changed = db.execute(
                "UPDATE goal_steps SET status=?, decision=?, "
                "summary=?, output_preview=?, audit_id=?, "
                "cost_usd=?, units=? WHERE id=?",
                (str(status)[:80], str(decision)[:80],
                 str(summary)[:2000], str(output)[:2000],
                 str(audit_id)[:200] if audit_id is not None else None,
                 str(parsed), units, row_id)).rowcount
            db.commit()
        if changed != 1:
            raise GoalError(f"goal step row {row_id} missing")

    def record_step(self, *, goal_id: str, step_index: int,
                    attempt: int, task: str, status: str,
                    decision: str, summary: str, output: str,
                    audit_id: str | None, cost_usd: str,
                    units: int = 1) -> int:
        row_id = self.begin_step(
            goal_id=goal_id, step_index=step_index, attempt=attempt,
            task=task)
        self.finish_step(
            row_id, status=status, decision=decision, summary=summary,
            output=output, audit_id=audit_id, cost_usd=cost_usd,
            units=units)
        return row_id

    @staticmethod
    def _validate_query_limit(limit: int) -> int:
        if not isinstance(limit, int) or isinstance(limit, bool) \
                or not 1 <= limit <= 5000:
            raise GoalError("limit must be within [1, 5000]")
        return limit

    def steps(self, goal_id: str,
              limit: int = MAX_STEPS_QUERY) -> list[dict]:
        """步骤查询限量：返回最近 limit 行（时间升序）。"""
        limit = self._validate_query_limit(limit)
        with closing(self._connect()) as db:
            rows = [dict(r) for r in db.execute(
                "SELECT * FROM goal_steps WHERE goal_id=? "
                "ORDER BY id DESC LIMIT ?", (goal_id, limit))]
        rows.reverse()
        return rows

    def steps_by_ids(self, row_ids: list[int]) -> list[dict]:
        if not row_ids:
            return []
        placeholders = ",".join("?" for _ in row_ids)
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(
                f"SELECT * FROM goal_steps WHERE id IN ({placeholders}) "
                "ORDER BY id", row_ids)]

    def audit(self, goal_id: str, event: str, detail: str = "") -> None:
        with closing(self._connect()) as db:
            db.execute(
                "INSERT INTO goal_audit(goal_id,at,event,detail) "
                "VALUES (?,?,?,?)",
                (goal_id, _now(), str(event)[:80],
                 str(detail)[:2000]))
            db.commit()

    def audit_events(self, goal_id: str,
                     limit: int = MAX_STEPS_QUERY) -> list[dict]:
        """审计查询限量：返回最近 limit 行（时间升序）。"""
        limit = self._validate_query_limit(limit)
        with closing(self._connect()) as db:
            rows = [dict(r) for r in db.execute(
                "SELECT * FROM goal_audit WHERE goal_id=? "
                "ORDER BY id DESC LIMIT ?", (goal_id, limit))]
        rows.reverse()
        return rows

    def recover_interrupted(
            self, *, stale_after_seconds: int = 3600,
            now: datetime | None = None) -> list[dict]:
        """回收进程中断遗留的 running 目标（结果未知，绝不自动重放）。

        仅回收 updated_at 超过 stale_after_seconds 未更新的 running
        目标：标记 failed + 审计事件 + 告警，之后可人工调整后重跑。
        调用方须确认无活跃 runner 正在推进这些目标（阈值即护栏，
        新鲜 running 一律不动）。返回被回收目标摘要列表。
        """
        if type(stale_after_seconds) is not int \
                or not 60 <= stale_after_seconds <= 7 * 86400:
            raise GoalError(
                "stale_after_seconds must be within [60, 604800]")
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            raise GoalError("now must be timezone-aware")
        cutoff = (moment.astimezone(timezone.utc)
                  - timedelta(seconds=stale_after_seconds)).isoformat()
        stamp = moment.astimezone(timezone.utc).isoformat()
        recovered: list[dict] = []
        with closing(sqlite3.connect(
                self.db_path, isolation_level=None, timeout=30)) as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT goal_id, title, steps_used FROM agent_goals "
                "WHERE status=? AND updated_at<=?",
                (GOAL_RUNNING, cutoff)).fetchall()
            for goal_id, title, steps_used in rows:
                summary = ("进程中断回收：目标停留在 running 且超过 "
                           f"{stale_after_seconds}s 未更新，结果未知，"
                           "未自动重放；确认无活跃运行后可重跑。")
                changed = db.execute(
                    "UPDATE agent_goals SET status=?, summary=?, "
                    "run_lease=NULL, updated_at=? WHERE goal_id=? "
                    "AND status=? AND updated_at<=?",
                    (GOAL_FAILED, summary, stamp, goal_id,
                     GOAL_RUNNING, cutoff)).rowcount
                if changed != 1:
                    continue  # 心跳已刷新，活 runner 不回收
                # intent 行结果未知：标记 interrupted，计量保留。
                db.execute(
                    "UPDATE goal_steps SET status='interrupted', "
                    "decision='recovered' WHERE goal_id=? "
                    "AND status='running' AND decision='intent'",
                    (goal_id,))
                db.execute(
                    "INSERT INTO goal_audit(goal_id,at,event,detail) "
                    "VALUES (?,?,?,?)",
                    (goal_id, stamp, "goal_interrupted_recovered",
                     f"steps_used={steps_used} "
                     f"stale_after_seconds={stale_after_seconds}"))
                recovered.append({
                    "goal_id": goal_id, "title": title,
                    "steps_used": steps_used, "status": GOAL_FAILED})
            db.commit()
        for item in recovered:
            try:
                AlertStore(self.db_path).raise_alert(
                    source="goals", category="interrupted_recovered",
                    severity="warning",
                    message=(f"目标「{item['title']}」进程中断已回收"
                             "为 failed（结果未知，未自动重放）"),
                    dedupe_key=f"goal:{item['goal_id']}:interrupted")
            except Exception:
                pass  # 告警失败不拖垮回收，审计仍在
        return recovered


class MockGoalPlanner:
    """确定性 Mock 目标规划器：描述按连接词拆子任务。

    真实模型接入后只替换分解来源，预算/验收/审计门不变。
    """

    def decompose(self, goal: Goal) -> tuple[str, ...]:
        parts = [p.strip(" ，,") for p in _SPLIT_RE.split(
            goal.description) if p.strip(" ，,")]
        tasks = [p for p in parts if len(p) >= 2] or [goal.description]
        # 去重保序，避免同一步重复烧预算。
        seen: set[str] = set()
        unique = []
        for task in tasks:
            if task not in seen:
                seen.add(task)
                unique.append(task)
        return tuple(unique[:MAX_STEPS_HARD_CAP])


StepExecutor = Callable[[str, Goal, int], StepResult]
Reviewer = Callable[[Goal, list[dict], str], tuple[str, str]]


def default_reviewer(goal: Goal, steps: list[dict],
                     combined_output: str) -> tuple[str, str]:
    """审计员验收（离线规则版）：步骤全成功 + 验收标记齐全。

    验收标准为自由文本时以「标记出现在产出中」为硬检查；无标记
    命中的标准逐条列出，任一缺失即 FAIL，绝不放水标记完成。
    """
    checks: list[tuple[str, bool]] = []
    succeeded = [s for s in steps if s["status"] == "completed"]
    checks.append(("steps_succeeded", bool(succeeded) and
                   len({s["step_index"] for s in succeeded}) >= 1))
    checks.append(("audit_ids_present",
                   any(s.get("audit_id") for s in succeeded)))
    for criterion in goal.acceptance:
        checks.append((f"acceptance:{criterion[:40]}",
                       criterion in combined_output))
    verdict = "PASS" if all(ok for _, ok in checks) else "FAIL"
    summary = (f"审计员目标验收 {verdict}："
               + "；".join(f"{name}={'ok' if ok else 'missing'}"
                           for name, ok in checks))
    return verdict, summary


class GoalRunner:
    """自主循环：执行 -> 评估 -> 决定下一步，预算硬上限。

    executor(task, goal, step_index) -> StepResult；
    reviewer(goal, steps, combined_output) -> (verdict, summary)，
    默认 default_reviewer；memory 可选，目标完成才沉淀经验。
    """

    def __init__(self, store: GoalStore, executor: StepExecutor, *,
                 planner: MockGoalPlanner | None = None,
                 reviewer: Reviewer | None = None,
                 memory: Any = None,
                 max_adjust_retries: int = 1,
                 improvement: Any = None,
                 autonomy: bool = False,
                 self_checker: StepSelfChecker | None = None,
                 experience_store: ExperienceTemplateStore | None = None,
                 max_self_check_retries: int = 2,
                 similarity_threshold: float =
                 DEFAULT_SIMILARITY_THRESHOLD):
        if not 0 <= max_adjust_retries <= 3:
            raise GoalError("max_adjust_retries must be within [0, 3]")
        if type(max_self_check_retries) is not int \
                or not 0 <= max_self_check_retries <= 3:
            raise GoalError(
                "max_self_check_retries must be within [0, 3]")
        self.store = store
        self.executor = executor
        self.planner = planner or MockGoalPlanner()
        self.reviewer = reviewer or default_reviewer
        self.memory = memory
        self.max_adjust_retries = max_adjust_retries
        self.improvement = improvement
        # 自主性深化（自规划树/自检/经验复用）：显式开启，
        # CLI 默认开启；开启不改变预算/验收/安全门。
        self.autonomy = bool(autonomy)
        self.self_checker = self_checker or (
            StepSelfChecker() if self.autonomy else None)
        self.experience_store = experience_store or (
            ExperienceTemplateStore(store.db_path)
            if self.autonomy else None)
        self.max_self_check_retries = max_self_check_retries
        self.similarity_threshold = similarity_threshold
        self.last_plan: GoalPlan | None = None

    def build_plan(self, goal: Goal) -> GoalPlan:
        """自规划：先检索相似成功路径复用，否则自分解子目标树。"""
        if self.experience_store is not None:
            try:
                self.experience_store.seed_from_completed_goals(
                    self.store)
                reused = self.experience_store.plan_for_goal(
                    goal, threshold=self.similarity_threshold)
            except Exception:
                reused = None  # 经验层故障回退自分解，不拖垮目标
            if reused is not None:
                return reused
        return HierarchicalGoalPlanner().plan(goal)

    def run(self, goal_id: str) -> GoalRunResult:
        goal = self.store.get(goal_id)
        if goal is None:
            raise GoalError(f"unknown goal {goal_id}")
        if goal.status not in GOAL_RERUNNABLE:
            raise GoalError(
                f"goal {goal_id} status {goal.status} cannot run")
        plan: GoalPlan | None = None
        leaf_acceptance: list[tuple[str, ...]] = []
        if self.autonomy:
            plan = self.build_plan(goal)
            self.last_plan = plan
            ordered = plan.execution_order()
            tasks = tuple(leaf.task for leaf in ordered)
            leaf_acceptance = [leaf.acceptance for leaf in ordered]
        else:
            tasks = self.planner.decompose(goal)
        max_cost = Decimal(goal.max_cost_usd)
        steps_used = 0
        cost_used = Decimal("0")
        decisions: list[str] = []
        outputs: list[str] = []
        self_check_scores: list[float] = []
        run_row_ids: list[int] = []
        lease = uuid.uuid4().hex
        if not self.store.claim_run(goal_id, run_lease=lease):
            raise GoalError(
                f"goal {goal_id} already running or not rerunnable; "
                "concurrent run refused")
        # 终身预算：克隆家族共享累计用量（goal_steps 全历史，
        # claim 只重置本次计数），上限取家族最小；全局用量
        # 快照一并绑定本次运行。
        family = self.store.family_lifetime(goal_id)
        lifetime_prior_steps = family["used_steps"]
        lifetime_prior_cost = family["used_cost"]
        lifetime_cap_steps = family["cap_steps"]
        lifetime_max_cost = family["cap_cost"]
        global_prior_steps = family["global_steps"]
        global_prior_cost = family["global_cost"]
        self.store.audit(
            goal_id, "goal_run_started",
            f"tasks={len(tasks)} max_steps={goal.max_steps} "
            f"max_cost_usd={max_cost} "
            f"lifetime_steps={lifetime_prior_steps}/"
            f"{lifetime_cap_steps} "
            f"lifetime_cost={lifetime_prior_cost}/"
            f"{lifetime_max_cost} "
            f"family={','.join(family['goal_ids'])} "
            f"global_steps={global_prior_steps}/{GLOBAL_MAX_STEPS} "
            f"global_cost={global_prior_cost}/{GLOBAL_MAX_COST_USD}")
        if plan is not None:
            self.store.audit(
                goal_id, "goal_plan",
                f"source={plan.source} reused_from={plan.reused_from} "
                f"similarity={plan.similarity} "
                f"leaves={len(tasks)} "
                f"budget_feasible={plan.budget_feasible} "
                + "; ".join(
                    f"{leaf.subgoal_id}:{leaf.task[:40]}"
                    f"[steps={leaf.budget_steps},"
                    f"cost={leaf.budget_cost_usd},"
                    f"deps={','.join(leaf.depends_on) or '-'}]"
                    for leaf in plan.execution_order()))

        def finish(status: str, verdict: str | None,
                   summary: str) -> GoalRunResult:
            stored_id = None
            if status == GOAL_COMPLETED and self.memory is not None:
                try:
                    stored = self.memory.remember(
                        f"目标「{goal.title}」自主循环完成"
                        f"（{steps_used} 步，模拟成本 {cost_used} USD），"
                        f"验收标准 {list(goal.acceptance)} 通过审计复核。",
                        tags=["goal", "experience"], importance=0.8,
                        source=f"goal:{goal_id}")
                    stored_id = stored.memory_id
                except Exception:
                    pass  # 记忆沉淀失败不拖垮完成判定
            template_id = None
            if status == GOAL_COMPLETED and plan is not None \
                    and self.experience_store is not None:
                try:
                    template = self.experience_store.record(
                        title=goal.title,
                        description=goal.description, plan=plan,
                        source_goal_id=goal_id,
                        steps_used=steps_used)
                    template_id = template.template_id
                    self.store.audit(
                        goal_id, "goal_template_recorded",
                        f"template={template_id} "
                        f"leaves={len(template.leaf_tasks)}")
                except Exception:
                    pass  # 模板沉淀失败不拖垮完成判定，审计仍在
            try:
                # 租约条件更新：已被 recover/接管时不覆盖新状态。
                self.store.update(
                    goal_id, status=status,
                    steps_used=min(steps_used,
                                   LIFETIME_MAX_STEPS_HARD_CAP),
                    cost_used_usd=str(cost_used),
                    verdict=(str(verdict)[:80]
                             if verdict is not None else None),
                    summary=summary, run_lease=lease)
            except GoalError:
                self.store.audit(
                    goal_id, "goal_finish_suppressed",
                    f"status={status} lease lost; existing DB "
                    "status preserved")
            review_id = None
            if self.improvement is not None:
                try:
                    record = self.improvement.review(
                        task_id=goal_id, kind="goal", category="goal",
                        status=status, verdict=verdict, summary=summary,
                        goal=goal.title, steps=steps_used)
                    review_id = record.review_id
                except Exception:
                    pass
            if status in (GOAL_FAILED, GOAL_BUDGET_EXCEEDED,
                          GOAL_ACCEPTANCE_FAILED):
                try:
                    AlertStore(self.store.db_path).raise_alert(
                        source="goals", category=status,
                        severity="critical"
                        if status == GOAL_BUDGET_EXCEEDED else "warning",
                        message=f"目标「{goal.title}」{status}：{summary[:300]}",
                        dedupe_key=f"goal:{goal_id}:{status}")
                except Exception:
                    pass  # 告警失败不拖垮目标循环，审计仍在
            self.store.audit(
                goal_id, "goal_run_finished",
                f"status={status} verdict={verdict} "
                f"steps={steps_used} cost={cost_used} "
                f"lifetime_steps={lifetime_prior_steps + steps_used}/"
                f"{lifetime_cap_steps} "
                f"lifetime_cost={lifetime_prior_cost + cost_used}/"
                f"{lifetime_max_cost} {summary[:300]}")
            return GoalRunResult(
                goal_id=goal_id, status=status, verdict=verdict,
                steps_used=steps_used, cost_used_usd=str(cost_used),
                decisions=tuple(decisions), summary=summary,
                stored_memory_id=stored_id, review_id=review_id,
                plan_source=plan.source if plan else "decomposed",
                reused_from=plan.reused_from if plan else None,
                template_id=template_id,
                self_check_scores=tuple(self_check_scores),
                lifetime_steps_used=lifetime_prior_steps + steps_used,
                lifetime_cost_used_usd=str(
                    lifetime_prior_cost + cost_used),
                lifetime_max_steps=lifetime_cap_steps,
                lifetime_max_cost_usd=str(lifetime_max_cost))

        # 终身/全局预算已耗尽：拒绝执行任何一步（不烧新预算）。
        if lifetime_prior_steps >= lifetime_cap_steps \
                or lifetime_prior_cost + STEP_COST_FLOOR \
                > lifetime_max_cost:
            decisions.append("fail:lifetime_budget_exhausted")
            return finish(
                GOAL_BUDGET_EXCEEDED, None,
                f"终身预算已耗尽（累计步数 "
                f"{lifetime_prior_steps}/{lifetime_cap_steps}、"
                f"累计成本 {lifetime_prior_cost}/"
                f"{lifetime_max_cost} USD），拒绝再跑；显式调高"
                "终身预算（--lifetime-max-steps/"
                "--lifetime-max-cost）后才可继续。")
        if global_prior_steps >= GLOBAL_MAX_STEPS \
                or global_prior_cost + STEP_COST_FLOOR \
                > GLOBAL_MAX_COST_USD:
            decisions.append("fail:global_budget_exhausted")
            return finish(
                GOAL_BUDGET_EXCEEDED, None,
                f"全局预算已耗尽（累计步数 "
                f"{global_prior_steps}/{GLOBAL_MAX_STEPS}、"
                f"累计成本 {global_prior_cost}/"
                f"{GLOBAL_MAX_COST_USD} USD），拒绝再跑并上报。")

        for index, task in enumerate(tasks):
            attempt = 0
            adjust_used = 0
            self_check_used = 0
            current_task = task
            while True:
                # 预算硬上限：执行前检查（单次/终身/全局三上限，
                # 先到者绑定），超限自动停并上报。
                if lifetime_prior_steps + steps_used \
                        >= lifetime_cap_steps:
                    decisions.append("fail:lifetime_budget_steps")
                    return finish(
                        GOAL_BUDGET_EXCEEDED, None,
                        f"终身步数预算耗尽（累计 "
                        f"{lifetime_prior_steps + steps_used}/"
                        f"{lifetime_cap_steps}），目标未完成，"
                        "已自动停止并上报；显式调高终身预算后"
                        "才可继续。")
                if steps_used >= goal.max_steps:
                    decisions.append("fail:budget_steps")
                    return finish(
                        GOAL_BUDGET_EXCEEDED, None,
                        f"步数预算耗尽（{steps_used}/{goal.max_steps}），"
                        f"目标未完成，已自动停止并上报。")
                if global_prior_steps + steps_used >= GLOBAL_MAX_STEPS:
                    decisions.append("fail:global_budget_steps")
                    return finish(
                        GOAL_BUDGET_EXCEEDED, None,
                        f"全局步数预算耗尽（累计 "
                        f"{global_prior_steps + steps_used}/"
                        f"{GLOBAL_MAX_STEPS}），已自动停止并上报。")
                if lifetime_prior_cost + cost_used + STEP_COST_FLOOR \
                        > lifetime_max_cost:
                    decisions.append("fail:lifetime_budget_cost")
                    return finish(
                        GOAL_BUDGET_EXCEEDED, None,
                        f"终身成本预算耗尽（累计 "
                        f"{lifetime_prior_cost + cost_used}/"
                        f"{lifetime_max_cost} USD），目标未完成，"
                        "已自动停止并上报；显式调高终身预算后"
                        "才可继续。")
                if cost_used + STEP_COST_FLOOR > max_cost:
                    decisions.append("fail:budget_cost")
                    return finish(
                        GOAL_BUDGET_EXCEEDED, None,
                        f"成本预算耗尽（{cost_used}/{max_cost} USD），"
                        f"目标未完成，已自动停止并上报。")
                if global_prior_cost + cost_used + STEP_COST_FLOOR \
                        > GLOBAL_MAX_COST_USD:
                    decisions.append("fail:global_budget_cost")
                    return finish(
                        GOAL_BUDGET_EXCEEDED, None,
                        f"全局成本预算耗尽（累计 "
                        f"{global_prior_cost + cost_used}/"
                        f"{GLOBAL_MAX_COST_USD} USD），"
                        "已自动停止并上报。")
                attempt += 1
                steps_used += 1
                # 执行前先落 intent 记录并刷新心跳：进程崩溃/
                # 自检异常时该步已计数，不可免费重放。
                row_id = self.store.begin_step(
                    goal_id=goal_id, step_index=index,
                    attempt=attempt, task=current_task)
                run_row_ids.append(row_id)
                self.store.update(
                    goal_id, steps_used=steps_used,
                    cost_used_usd=str(cost_used), run_lease=lease)
                try:
                    result = self.executor(current_task, goal, index)
                except Exception as exc:  # executor 异常按步失败处理
                    result = StepResult(
                        status="failed",
                        summary=f"executor error: {type(exc).__name__}")
                if not isinstance(result, StepResult):
                    result = StepResult(
                        status="failed",
                        summary="executor returned invalid result")
                result_status = str(result.status or "failed")[:80]
                result_output = result.output \
                    if isinstance(result.output, str) else ""
                result_summary = result.summary \
                    if isinstance(result.summary, str) else ""
                # 实际步单位（技能多步按实计量）；非法回报
                # fail-closed 按上限计，必然触发预算停机。
                raw_units = result.step_units
                if isinstance(raw_units, int) \
                        and not isinstance(raw_units, bool) \
                        and 1 <= raw_units <= MAX_STEP_UNITS:
                    units = raw_units
                else:
                    units = MAX_STEP_UNITS
                steps_used += units - 1
                # 单步成本：记账封顶为剩余额度（单次/终身/全局
                # 取最小剩余）；非法字符串/NaN/Infinity/负数
                # 按全额预算记账（同口径）并标记超限停机。
                remaining = min(
                    max_cost - cost_used,
                    lifetime_max_cost
                    - (lifetime_prior_cost + cost_used),
                    GLOBAL_MAX_COST_USD
                    - (global_prior_cost + cost_used))
                overrun = False
                if result.cost_usd is None or result.cost_usd == "":
                    step_cost = STEP_COST_FLOOR * units
                else:
                    parsed_cost = _parse_decimal(result.cost_usd)
                    if parsed_cost is None or parsed_cost < 0:
                        step_cost = remaining
                        overrun = True
                    else:
                        step_cost = parsed_cost
                if step_cost < STEP_COST_FLOOR:
                    step_cost = STEP_COST_FLOOR
                if step_cost > remaining:
                    step_cost = remaining
                    overrun = True
                cost_used += step_cost
                succeeded = result_status == "completed"
                self_check = None
                self_check_error = False
                if succeeded and self.self_checker is not None:
                    try:
                        self_check = self.self_checker.evaluate(
                            task=task, status=result_status,
                            output=result_output,
                            summary=result_summary,
                            audit_id=result.audit_id,
                            acceptance=(leaf_acceptance[index]
                                        if index < len(leaf_acceptance)
                                        else ()),
                            previous_outputs=outputs,
                            attempt=self_check_used + 1)
                    except Exception as exc:
                        # 自检异常：本步已 intent 计数，按失败停机。
                        self_check_error = True
                        succeeded = False
                        self.store.audit(
                            goal_id, "goal_self_check_error",
                            f"step={index} attempt={attempt} "
                            f"error={type(exc).__name__}")
                    if self_check is not None:
                        self_check_scores.append(self_check.score)
                        self.store.audit(
                            goal_id, "goal_self_check",
                            f"step={index} attempt={attempt} "
                            f"score={self_check.score:.3f} "
                            f"completeness={self_check.completeness:.3f} "
                            f"consistency={self_check.consistency:.3f} "
                            f"passed={self_check.passed} "
                            f"issues={'/'.join(self_check.issues)[:300]}")
                        if not self_check.passed:
                            succeeded = False
                if overrun:
                    decision = "fail:budget_cost_overrun"
                elif steps_used > goal.max_steps \
                        or lifetime_prior_steps + steps_used \
                        > lifetime_cap_steps \
                        or global_prior_steps + steps_used \
                        > GLOBAL_MAX_STEPS:
                    decision = "fail:budget_steps_overrun"
                    overrun = True
                elif succeeded:
                    decision = "continue" if index < len(tasks) - 1 \
                        else "evaluate"
                    outputs.append(result_output)
                elif self_check_error:
                    decision = "fail:self_check_error"
                elif self_check is not None and not self_check.passed \
                        and self_check.strategy is not None \
                        and self_check_used \
                        < self.max_self_check_retries:
                    decision = f"self_check_retry:{self_check.strategy}"
                elif self_check is not None and not self_check.passed:
                    decision = "fail:self_check"
                elif adjust_used < self.max_adjust_retries:
                    decision = "adjust"
                else:
                    decision = "fail:step_failed"
                decisions.append(decision)
                self.store.finish_step(
                    row_id, status=result_status, decision=decision,
                    summary=result_summary, output=result_output,
                    audit_id=result.audit_id
                    if isinstance(result.audit_id, str) else None,
                    cost_usd=str(step_cost), units=units)
                self.store.audit(
                    goal_id, "goal_step",
                    f"step={index} attempt={attempt} "
                    f"status={result_status} decision={decision} "
                    f"units={units} cost={step_cost} "
                    f"total_cost={cost_used}")
                # 每步刷新心跳（updated_at）+租约条件防覆盖。
                self.store.update(
                    goal_id,
                    steps_used=min(steps_used,
                                   LIFETIME_MAX_STEPS_HARD_CAP),
                    cost_used_usd=str(cost_used), run_lease=lease)
                if overrun:
                    return finish(
                        GOAL_BUDGET_EXCEEDED, None,
                        f"单步计量超限停机（步数 {steps_used}/"
                        f"{goal.max_steps}、成本 {cost_used}/"
                        f"{max_cost} USD、终身累计 "
                        f"{lifetime_prior_steps + steps_used}/"
                        f"{lifetime_cap_steps} 步、"
                        f"{lifetime_prior_cost + cost_used}/"
                        f"{lifetime_max_cost} USD），记账已封顶为"
                        "剩余额度，目标未完成，已自动停止并上报。")
                if succeeded:
                    break
                if decision.startswith("self_check_retry:"):
                    # 自检低分：换策略重试（有界，预算照常扣）。
                    self_check_used += 1
                    current_task = apply_strategy(
                        task, decision.split(":", 1)[1])
                    continue
                if decision == "adjust":
                    # 调整：换更具体的表述重试同一步（Mock 策略）。
                    adjust_used += 1
                    current_task = f"查看项目结构并完成：{task}"
                    continue
                reason = ("自检异常" if decision == "fail:self_check_error"
                          else "自检低分换策略重试后仍不达标"
                          if decision == "fail:self_check"
                          else "调整重试后仍失败")
                return finish(
                    GOAL_FAILED, None,
                    f"子任务 {index + 1}/{len(tasks)}「{task[:80]}」"
                    f"{reason}（{result_summary[:200]}），"
                    f"已停止并上报。")

        # 全部子任务执行完：审计员复核验收，失败不标记完成。
        combined = "\n".join(outputs)
        recent = self.store.steps_by_ids(run_row_ids)
        try:
            verdict, review_summary = self.reviewer(
                goal, recent, combined)
        except Exception as exc:
            verdict, review_summary = (
                "FAIL", f"审计员验收异常 {type(exc).__name__}，"
                "不标记完成。")
        self.store.audit(goal_id, "goal_acceptance_review",
                         review_summary)
        if verdict != "PASS":
            decisions.append("fail:acceptance")
            return finish(
                GOAL_ACCEPTANCE_FAILED, verdict,
                f"子任务已执行但验收未通过，不标记完成。{review_summary}")
        decisions.append("complete")
        return finish(
            GOAL_COMPLETED, verdict,
            f"目标完成：{len(tasks)} 个子任务、{steps_used} 步、"
            f"模拟成本 {cost_used} USD。{review_summary}")
