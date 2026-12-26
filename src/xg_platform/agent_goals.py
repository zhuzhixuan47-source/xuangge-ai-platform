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
    """单步执行结果（executor 返回）。cost 为模拟记账 USD。"""
    status: str                 # completed | failed | blocked...
    output: str = ""
    summary: str = ""
    audit_id: str | None = None
    cost_usd: str | None = None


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


def _validate_budget(max_steps: int, max_cost_usd: Any) -> Decimal:
    if not isinstance(max_steps, int) or isinstance(max_steps, bool) \
            or not 1 <= max_steps <= MAX_STEPS_HARD_CAP:
        raise GoalError(
            f"max_steps must be within [1, {MAX_STEPS_HARD_CAP}]")
    try:
        cost = Decimal(str(max_cost_usd))
    except (InvalidOperation, ValueError) as exc:
        raise GoalError("max_cost_usd must be a number") from exc
    if not cost.is_finite() or cost <= 0 \
            or cost > MAX_COST_HARD_CAP:
        raise GoalError(
            f"max_cost_usd must be within (0, {MAX_COST_HARD_CAP}]")
    return cost


def default_lifetime_budget(max_steps: int,
                            max_cost_usd: Any) -> tuple[int, Decimal]:
    """终身预算默认值：单次预算 × 倍数，不超过终身硬顶。"""
    steps = min(LIFETIME_MAX_STEPS_HARD_CAP,
                max_steps * LIFETIME_BUDGET_MULTIPLIER)
    cost = min(LIFETIME_MAX_COST_HARD_CAP,
               Decimal(str(max_cost_usd)) * LIFETIME_BUDGET_MULTIPLIER)
    return steps, cost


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
        try:
            cost = Decimal(str(lifetime_max_cost_usd))
        except (InvalidOperation, ValueError) as exc:
            raise GoalError(
                "lifetime_max_cost_usd must be a number") from exc
        if not cost.is_finite() or cost <= 0 \
                or cost > LIFETIME_MAX_COST_HARD_CAP:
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
            # 回填只写上限不改历史用量；累计用量以 goal_steps 为准。
            columns = {r[1] for r in db.execute(
                "PRAGMA table_info(agent_goals)")}
            for name, kind in (("lifetime_max_steps", "INTEGER"),
                               ("lifetime_max_cost_usd", "TEXT")):
                if name not in columns:
                    db.execute(
                        f"ALTER TABLE agent_goals ADD COLUMN {name} {kind}")
            legacy = db.execute(
                "SELECT goal_id, max_steps, max_cost_usd FROM agent_goals "
                "WHERE lifetime_max_steps IS NULL "
                "OR lifetime_max_cost_usd IS NULL").fetchall()
            for goal_id, max_steps, max_cost in legacy:
                steps, cost = default_lifetime_budget(
                    int(max_steps), max_cost)
                db.execute(
                    "UPDATE agent_goals SET lifetime_max_steps=?, "
                    "lifetime_max_cost_usd=? WHERE goal_id=?",
                    (steps, str(cost), goal_id))
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _row_goal(row: sqlite3.Row) -> Goal:
        keys = row.keys()
        lifetime_steps = row["lifetime_max_steps"] \
            if "lifetime_max_steps" in keys else None
        lifetime_cost = row["lifetime_max_cost_usd"] \
            if "lifetime_max_cost_usd" in keys else None
        if not lifetime_steps or not lifetime_cost:
            # 未迁移行（只读旧库等）：按单次预算派生，不放宽。
            derived_steps, derived_cost = default_lifetime_budget(
                int(row["max_steps"]), row["max_cost_usd"])
            lifetime_steps = lifetime_steps or derived_steps
            lifetime_cost = lifetime_cost or str(derived_cost)
        return Goal(
            goal_id=row["goal_id"], title=row["title"],
            description=row["description"],
            acceptance=tuple(json.loads(row["acceptance_json"])),
            max_steps=row["max_steps"],
            max_cost_usd=row["max_cost_usd"],
            lifetime_max_steps=int(lifetime_steps),
            lifetime_max_cost_usd=str(lifetime_cost),
            status=row["status"],
            steps_used=row["steps_used"],
            cost_used_usd=row["cost_used_usd"], verdict=row["verdict"],
            summary=row["summary"], created_at=row["created_at"],
            updated_at=row["updated_at"])

    def create(self, *, title: str, description: str,
               acceptance: list[str] | tuple[str, ...],
               max_steps: int = 10,
               max_cost_usd: Any = "0.10",
               lifetime_max_steps: int | None = None,
               lifetime_max_cost_usd: Any = None) -> Goal:
        title = (title or "").strip()
        description = (description or "").strip()
        if not title or len(title) > 200:
            raise GoalError("goal title must be 1..200 chars")
        if not description or len(description) > 4000:
            raise GoalError("goal description must be 1..4000 chars")
        criteria = tuple(a.strip() for a in acceptance
                         if isinstance(a, str) and a.strip())
        if not criteria or len(criteria) > 20:
            raise GoalError("goal requires 1..20 acceptance criteria")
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
        with closing(self._connect()) as db:
            db.execute(
                "INSERT INTO agent_goals(goal_id,title,description,"
                "acceptance_json,max_steps,max_cost_usd,"
                "lifetime_max_steps,lifetime_max_cost_usd,status,"
                "steps_used,cost_used_usd,verdict,summary,created_at,"
                "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (goal.goal_id, goal.title, goal.description,
                 json.dumps(list(criteria), ensure_ascii=False),
                 goal.max_steps, goal.max_cost_usd,
                 goal.lifetime_max_steps, goal.lifetime_max_cost_usd,
                 goal.status, 0, "0", None, "", stamp, stamp))
            db.execute(
                "INSERT INTO goal_audit(goal_id,at,event,detail) "
                "VALUES (?,?,?,?)",
                (goal.goal_id, stamp, "goal_created",
                 f"title={title[:120]} max_steps={max_steps} "
                 f"max_cost_usd={cost} "
                 f"lifetime_max_steps={lifetime_steps} "
                 f"lifetime_max_cost_usd={lifetime_cost}"))
            db.commit()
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
               lifetime_max_cost_usd: Any = None) -> Goal:
        goal = self.get(goal_id)
        if goal is None:
            raise GoalError(f"unknown goal {goal_id}")
        if max_steps is not None or max_cost_usd is not None:
            _validate_budget(
                max_steps if max_steps is not None else goal.max_steps,
                max_cost_usd if max_cost_usd is not None
                else goal.max_cost_usd)
        # 终身预算调整须显式给值；调单次预算不自动放大终身预算。
        lifetime_steps = lifetime_cost = None
        if lifetime_max_steps is not None \
                or lifetime_max_cost_usd is not None:
            lifetime_steps, lifetime_cost = _validate_lifetime_budget(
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
        if steps_used is not None:
            fields["steps_used"] = steps_used
        if cost_used_usd is not None:
            fields["cost_used_usd"] = cost_used_usd
        if verdict is not None:
            fields["verdict"] = verdict
        if summary is not None:
            fields["summary"] = summary[:2000]
        if max_steps is not None:
            fields["max_steps"] = max_steps
        if max_cost_usd is not None:
            fields["max_cost_usd"] = str(Decimal(str(max_cost_usd)))
        if lifetime_steps is not None:
            fields["lifetime_max_steps"] = lifetime_steps
        if lifetime_cost is not None:
            fields["lifetime_max_cost_usd"] = str(lifetime_cost)
        assignments = ", ".join(f"{k}=?" for k in fields)
        with closing(self._connect()) as db:
            db.execute(f"UPDATE agent_goals SET {assignments} "
                       "WHERE goal_id=?",
                       (*fields.values(), goal_id))
            db.commit()
        updated = self.get(goal_id)
        assert updated is not None
        return updated

    def claim_run(self, goal_id: str) -> bool:
        """Atomic claim: only one runner may move a rerunnable goal
        to running; concurrent runners lose and must not execute."""
        placeholders = ",".join("?" for _ in GOAL_RERUNNABLE)
        with closing(sqlite3.connect(
                self.db_path, isolation_level=None, timeout=10)) as db:
            db.execute("BEGIN IMMEDIATE")
            claimed = db.execute(
                f"UPDATE agent_goals SET status=?, steps_used=0,"
                f" cost_used_usd='0', verdict=NULL, summary='',"
                f" updated_at=? WHERE goal_id=?"
                f" AND status IN ({placeholders})",
                (GOAL_RUNNING, _now(), goal_id,
                 *sorted(GOAL_RERUNNABLE))).rowcount
            db.commit()
        return claimed == 1

    def cumulative_cost_usd(self, goal_id: str) -> str:
        total = Decimal("0")
        for step in self.steps(goal_id):
            try:
                value = Decimal(str(step.get("cost_usd")))
            except (InvalidOperation, ValueError):
                continue
            if value.is_finite() and value > 0:
                total += value
        return str(total)

    def cumulative_steps(self, goal_id: str) -> int:
        """跨运行累计步数（goal_steps 全历史，重跑不重置）。"""
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) FROM goal_steps WHERE goal_id=?",
                (goal_id,)).fetchone()
        return int(row[0]) if row else 0

    def lifetime_usage(self, goal_id: str) -> dict:
        """终身预算用量/剩余/是否耗尽（累计口径）。"""
        goal = self.get(goal_id)
        if goal is None:
            raise GoalError(f"unknown goal {goal_id}")
        steps_used = self.cumulative_steps(goal_id)
        cost_used = Decimal(self.cumulative_cost_usd(goal_id))
        cost_cap = Decimal(goal.lifetime_max_cost_usd)
        return {
            "goal_id": goal_id,
            "lifetime_steps_used": steps_used,
            "lifetime_max_steps": goal.lifetime_max_steps,
            "lifetime_steps_remaining": max(
                0, goal.lifetime_max_steps - steps_used),
            "lifetime_cost_used_usd": str(cost_used),
            "lifetime_max_cost_usd": goal.lifetime_max_cost_usd,
            "lifetime_cost_remaining_usd": str(
                max(Decimal("0"), cost_cap - cost_used)),
            "exhausted": steps_used >= goal.lifetime_max_steps
            or cost_used + STEP_COST_FLOOR > cost_cap,
        }

    def record_step(self, *, goal_id: str, step_index: int,
                    attempt: int, task: str, status: str,
                    decision: str, summary: str, output: str,
                    audit_id: str | None, cost_usd: str) -> None:
        with closing(self._connect()) as db:
            db.execute(
                "INSERT INTO goal_steps(goal_id,step_index,attempt,"
                "task,status,decision,summary,output_preview,audit_id,"
                "cost_usd,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (goal_id, step_index, attempt, task[:1000], status,
                 decision, summary[:2000], output[:2000], audit_id,
                 cost_usd, _now()))
            db.commit()

    def steps(self, goal_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM goal_steps WHERE goal_id=? ORDER BY id",
                (goal_id,))]

    def audit(self, goal_id: str, event: str, detail: str = "") -> None:
        with closing(self._connect()) as db:
            db.execute(
                "INSERT INTO goal_audit(goal_id,at,event,detail) "
                "VALUES (?,?,?,?)",
                (goal_id, _now(), event, detail[:2000]))
            db.commit()

    def audit_events(self, goal_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(
                "SELECT * FROM goal_audit WHERE goal_id=? ORDER BY id",
                (goal_id,))]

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
                db.execute(
                    "UPDATE agent_goals SET status=?, summary=?, "
                    "updated_at=? WHERE goal_id=? AND status=?",
                    (GOAL_FAILED, summary, stamp, goal_id,
                     GOAL_RUNNING))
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
        if not self.store.claim_run(goal_id):
            raise GoalError(
                f"goal {goal_id} already running or not rerunnable; "
                "concurrent run refused")
        # 终身预算：累计用量以 goal_steps 全历史为准（claim 只重置
        # 本次计数，不动历史步），本次可用额度 = 终身上限 - 累计。
        lifetime_prior_steps = self.store.cumulative_steps(goal_id)
        lifetime_prior_cost = Decimal(
            self.store.cumulative_cost_usd(goal_id))
        lifetime_max_cost = Decimal(goal.lifetime_max_cost_usd)
        self.store.audit(
            goal_id, "goal_run_started",
            f"tasks={len(tasks)} max_steps={goal.max_steps} "
            f"max_cost_usd={max_cost} "
            f"lifetime_steps={lifetime_prior_steps}/"
            f"{goal.lifetime_max_steps} "
            f"lifetime_cost={lifetime_prior_cost}/"
            f"{lifetime_max_cost}")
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
                stored = self.memory.remember(
                    f"目标「{goal.title}」自主循环完成"
                    f"（{steps_used} 步，模拟成本 {cost_used} USD），"
                    f"验收标准 {list(goal.acceptance)} 通过审计复核。",
                    tags=["goal", "experience"], importance=0.8,
                    source=f"goal:{goal_id}")
                stored_id = stored.memory_id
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
            self.store.update(
                goal_id, status=status, steps_used=steps_used,
                cost_used_usd=str(cost_used), verdict=verdict,
                summary=summary)
            review_id = None
            if self.improvement is not None:
                record = self.improvement.review(
                    task_id=goal_id, kind="goal", category="goal",
                    status=status, verdict=verdict, summary=summary,
                    goal=goal.title, steps=steps_used)
                review_id = record.review_id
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
                f"{goal.lifetime_max_steps} "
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
                lifetime_max_steps=goal.lifetime_max_steps,
                lifetime_max_cost_usd=goal.lifetime_max_cost_usd)

        # 终身预算已耗尽：拒绝执行任何一步（不烧新预算），
        # 须显式调高终身预算后才可再跑。
        if lifetime_prior_steps >= goal.lifetime_max_steps \
                or lifetime_prior_cost + STEP_COST_FLOOR \
                > lifetime_max_cost:
            decisions.append("fail:lifetime_budget_exhausted")
            return finish(
                GOAL_BUDGET_EXCEEDED, None,
                f"终身预算已耗尽（累计步数 "
                f"{lifetime_prior_steps}/{goal.lifetime_max_steps}、"
                f"累计成本 {lifetime_prior_cost}/"
                f"{lifetime_max_cost} USD），拒绝再跑；显式调高"
                "终身预算（--lifetime-max-steps/"
                "--lifetime-max-cost）后才可继续。")

        for index, task in enumerate(tasks):
            attempt = 0
            adjust_used = 0
            self_check_used = 0
            current_task = task
            while True:
                # 预算硬上限：执行前检查（单次与终身双上限，
                # 先到者绑定），超限自动停并上报。
                if lifetime_prior_steps + steps_used \
                        >= goal.lifetime_max_steps:
                    decisions.append("fail:lifetime_budget_steps")
                    return finish(
                        GOAL_BUDGET_EXCEEDED, None,
                        f"终身步数预算耗尽（累计 "
                        f"{lifetime_prior_steps + steps_used}/"
                        f"{goal.lifetime_max_steps}），目标未完成，"
                        "已自动停止并上报；显式调高终身预算后"
                        "才可继续。")
                if steps_used >= goal.max_steps:
                    decisions.append("fail:budget_steps")
                    return finish(
                        GOAL_BUDGET_EXCEEDED, None,
                        f"步数预算耗尽（{steps_used}/{goal.max_steps}），"
                        f"目标未完成，已自动停止并上报。")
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
                attempt += 1
                steps_used += 1
                try:
                    result = self.executor(current_task, goal, index)
                except Exception as exc:  # executor 异常按步失败处理
                    result = StepResult(
                        status="failed",
                        summary=f"executor error: {type(exc).__name__}")
                try:
                    step_cost = Decimal(str(result.cost_usd)) \
                        if result.cost_usd else STEP_COST_FLOOR
                    if not step_cost.is_finite() or step_cost > max_cost:
                        # NaN/Infinity/absurd single-step cost: charge
                        # the full budget so the loop stops, never crash
                        # leaving the goal stuck in running.
                        step_cost = max_cost + STEP_COST_FLOOR
                except (InvalidOperation, ValueError):
                    step_cost = STEP_COST_FLOOR
                if step_cost < STEP_COST_FLOOR:
                    step_cost = STEP_COST_FLOOR
                cost_used += step_cost
                succeeded = result.status == "completed"
                self_check = None
                if succeeded and self.self_checker is not None:
                    self_check = self.self_checker.evaluate(
                        task=task, status=result.status,
                        output=result.output or "",
                        summary=result.summary,
                        audit_id=result.audit_id,
                        acceptance=(leaf_acceptance[index]
                                    if index < len(leaf_acceptance)
                                    else ()),
                        previous_outputs=outputs,
                        attempt=self_check_used + 1)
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
                if succeeded:
                    decision = "continue" if index < len(tasks) - 1 \
                        else "evaluate"
                    outputs.append(result.output or "")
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
                self.store.record_step(
                    goal_id=goal_id, step_index=index, attempt=attempt,
                    task=current_task, status=result.status,
                    decision=decision, summary=result.summary,
                    output=result.output or "",
                    audit_id=result.audit_id, cost_usd=str(step_cost))
                self.store.audit(
                    goal_id, "goal_step",
                    f"step={index} attempt={attempt} "
                    f"status={result.status} decision={decision} "
                    f"cost={step_cost} total_cost={cost_used}")
                self.store.update(goal_id, steps_used=steps_used,
                                  cost_used_usd=str(cost_used))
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
                reason = ("自检低分换策略重试后仍不达标"
                          if decision == "fail:self_check"
                          else "调整重试后仍失败")
                return finish(
                    GOAL_FAILED, None,
                    f"子任务 {index + 1}/{len(tasks)}「{task[:80]}」"
                    f"{reason}（{result.summary[:200]}），"
                    f"已停止并上报。")
            if lifetime_prior_cost + cost_used > lifetime_max_cost:
                decisions.append("fail:lifetime_budget_cost")
                return finish(
                    GOAL_BUDGET_EXCEEDED, None,
                    f"终身成本预算超限（累计 "
                    f"{lifetime_prior_cost + cost_used}/"
                    f"{lifetime_max_cost} USD），目标未完成，"
                    "已自动停止并上报；显式调高终身预算后"
                    "才可继续。")
            if cost_used > max_cost:
                decisions.append("fail:budget_cost")
                return finish(
                    GOAL_BUDGET_EXCEEDED, None,
                    f"成本预算超限（{cost_used}/{max_cost} USD），"
                    f"目标未完成，已自动停止并上报。")

        # 全部子任务执行完：审计员复核验收，失败不标记完成。
        combined = "\n".join(outputs)
        steps = self.store.steps(goal_id)
        # 只看本次运行的步骤（重跑时旧步骤不计入验收）。
        recent = steps[-steps_used:] if steps_used else []
        verdict, review_summary = self.reviewer(goal, recent, combined)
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
