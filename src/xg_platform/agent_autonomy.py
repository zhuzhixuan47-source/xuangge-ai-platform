"""智能体自主性深化：自规划（子目标树）+ 自检 + 经验复用。

三件套（全离线、规则/Mock、零成本）：
1. HierarchicalGoalPlanner：复杂目标自动拆子目标树——顶层按
   顺序连接词分组、组内按枚举连接词拆叶子；叶子带依赖
   （顺序组串行、枚举组并行只依赖上一组）、步数/成本预算按
   复杂度权重分配（总和不超目标预算，叶子多于步数预算时
   明确标记不可行，绝不悄悄截断）、验收标准分派到相关叶子。
2. StepSelfChecker：每步产出质量自评（完整性 + 一致性），
   低分给出问题清单与换策略建议（refine 细化表述 →
   alternate 换方式），重试次数由调用方有界控制且仍受
   步数/成本硬预算约束。自检只决定重试与否，永不构成授权，
   也不能把失败/被拦截的步骤洗成成功。
3. ExperienceTemplateStore：目标完成且审计 PASS 后把成功路径
   （叶子任务序列）沉淀为计划模板；新目标先用本地 TF-IDF
   语义检索相似历史成功路径，命中阈值则复用其叶子序列
   （预算按新目标重新分配、验收按新目标重新分派）。模板
   含写/交易意图的叶子一律拒绝复用、回退自分解；复用后
   执行仍走既有 ticket/审计/审批安全门，经验永不构成授权。

本模块不联网、不启动 Listener/SCM、不降低任何安全门槛。
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Sequence

from .semantic_search import TfidfIndex

MAX_SUBGOALS = 50
MAX_DEPTH = 3
DEFAULT_SIMILARITY_THRESHOLD = 0.30
DEFAULT_SELF_CHECK_THRESHOLD = 0.6
MAX_SELF_CHECK_RETRIES_CAP = 3

# 顶层顺序连接词：分组之间串行依赖。
_SEQUENCE_SPLIT_RE = re.compile(
    r"[；;。\n]|，然后|然后|接着|之后|最后|先|再(?=[^，。；]{2,})")
# 组内枚举连接词：叶子并行（只依赖上一组）。
_PARALLEL_SPLIT_RE = re.compile(
    r"[、，,]|以及|并且|同时|(?<!合)并(?=[^，。；、]{2,})"
    r"|和(?=[^，。；、]{2,})")
_LEAD_VERBS = ("查看", "检查", "分析", "审查", "审计", "汇总",
               "统计", "搜索", "读取", "解析", "评估", "对比")
# 模板复用拒绝清单：写/交易意图叶子绝不因经验复用被执行，
# 与对话层写意图拦截同口径（拦截面只增不减）。
_UNSAFE_TEMPLATE_WORDS = (
    "写文件", "写入", "修改文件", "改代码", "改文件", "删除",
    "新建文件", "创建文件", "覆盖文件", "编辑文件", "下单",
    "买入", "卖出", "开仓", "平仓", "转账", "提现", "执行命令",
    "运行命令", "shell", "rm ", "del ",
)
_COMPLEXITY_HINTS = (
    "分析", "审查", "审计", "报告", "评估", "对比", "排查",
    "优化", "设计", "汇总", "检查", "验证",
)
_CONTRADICTION_WORDS = (
    "失败", "错误", "异常", "未完成", "无法", "blocked",
    "error", "failed", "denied", "拒绝", "超时", "timeout",
)


class AutonomyError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class SubGoal:
    subgoal_id: str
    task: str
    depth: int = 1
    parent_id: str | None = None
    depends_on: tuple[str, ...] = ()
    budget_steps: int = 1
    budget_cost_usd: str = "0"
    acceptance: tuple[str, ...] = ()
    weight: float = 1.0
    is_leaf: bool = True

    def to_dict(self) -> dict:
        return {
            "subgoal_id": self.subgoal_id, "task": self.task,
            "depth": self.depth, "parent_id": self.parent_id,
            "depends_on": list(self.depends_on),
            "budget_steps": self.budget_steps,
            "budget_cost_usd": self.budget_cost_usd,
            "acceptance": list(self.acceptance),
            "weight": round(self.weight, 3), "is_leaf": self.is_leaf,
        }


@dataclass(frozen=True)
class GoalPlan:
    title: str
    subgoals: tuple[SubGoal, ...]
    max_steps: int
    max_cost_usd: str
    source: str = "decomposed"   # decomposed | experience_template
    reused_from: str | None = None
    similarity: float | None = None
    notes: tuple[str, ...] = ()

    def leaves(self) -> tuple[SubGoal, ...]:
        return tuple(s for s in self.subgoals if s.is_leaf)

    @property
    def budget_feasible(self) -> bool:
        return len(self.leaves()) <= self.max_steps

    def execution_order(self) -> tuple[SubGoal, ...]:
        """叶子拓扑序（依赖先行、同层保原序）；环/坏依赖报错。"""
        leaves = {s.subgoal_id: s for s in self.leaves()}
        order: list[SubGoal] = []
        state: dict[str, int] = {}  # 0 未访 1 在栈 2 完成

        def visit(node: SubGoal) -> None:
            mark = state.get(node.subgoal_id, 0)
            if mark == 2:
                return
            if mark == 1:
                raise AutonomyError(
                    f"subgoal dependency cycle at {node.subgoal_id}")
            state[node.subgoal_id] = 1
            for dep in node.depends_on:
                target = leaves.get(dep)
                if target is None:
                    raise AutonomyError(
                        f"subgoal {node.subgoal_id} depends on "
                        f"unknown/non-leaf {dep}")
                visit(target)
            state[node.subgoal_id] = 2
            order.append(node)

        for leaf in self.leaves():
            visit(leaf)
        return tuple(order)

    def validate(self) -> None:
        ids = [s.subgoal_id for s in self.subgoals]
        if len(ids) != len(set(ids)):
            raise AutonomyError("duplicate subgoal ids")
        if len(self.subgoals) > MAX_SUBGOALS:
            raise AutonomyError("too many subgoals")
        if any(s.depth > MAX_DEPTH for s in self.subgoals):
            raise AutonomyError("subgoal tree too deep")
        leaves = self.leaves()
        if not leaves:
            raise AutonomyError("plan has no executable leaves")
        total_steps = sum(s.budget_steps for s in leaves)
        if total_steps > self.max_steps:
            raise AutonomyError(
                "allocated steps exceed goal step budget")
        try:
            total_cost = sum(
                (Decimal(s.budget_cost_usd) for s in leaves),
                Decimal("0"))
            cap = Decimal(str(self.max_cost_usd))
        except InvalidOperation as exc:
            raise AutonomyError("invalid budget cost") from exc
        if total_cost > cap:
            raise AutonomyError(
                "allocated cost exceeds goal cost budget")
        self.execution_order()  # 依赖存在且无环

    def to_dict(self) -> dict:
        return {
            "title": self.title, "source": self.source,
            "reused_from": self.reused_from,
            "similarity": self.similarity,
            "max_steps": self.max_steps,
            "max_cost_usd": self.max_cost_usd,
            "budget_feasible": self.budget_feasible,
            "notes": list(self.notes),
            "subgoals": [s.to_dict() for s in self.subgoals],
            "execution_order": [s.subgoal_id
                                for s in self.execution_order()],
        }

    def render_tree(self) -> str:
        lines = [f"目标「{self.title}」计划（来源 {self.source}"
                 + (f"，复用 {self.reused_from}"
                    f" 相似度 {self.similarity:.2f}"
                    if self.reused_from and self.similarity is not None
                    else "")
                 + f"，步数预算 {self.max_steps}、"
                   f"成本预算 {self.max_cost_usd} USD"
                 + ("" if self.budget_feasible
                    else "，⚠️ 叶子数超步数预算不可行")
                 + "）"]
        for node in self.subgoals:
            indent = "  " * node.depth
            kind = "叶子" if node.is_leaf else "分组"
            deps = (f" 依赖 {','.join(node.depends_on)}"
                    if node.depends_on else "")
            budget = (f" 预算 {node.budget_steps} 步/"
                      f"{node.budget_cost_usd} USD"
                      if node.is_leaf else "")
            accept = (f" 验收 {'/'.join(node.acceptance)}"
                      if node.acceptance else "")
            lines.append(f"{indent}- [{node.subgoal_id}] ({kind}) "
                         f"{node.task}{deps}{budget}{accept}")
        for note in self.notes:
            lines.append(f"  注：{note}")
        return "\n".join(lines)


def _complexity_weight(task: str) -> float:
    weight = 1.0 + min(len(task), 60) / 60.0
    weight += 0.5 * sum(1 for hint in _COMPLEXITY_HINTS
                        if hint in task)
    return round(weight, 3)


def _allocate_budgets(leaves: list[SubGoal], *, max_steps: int,
                      max_cost: Decimal) -> list[SubGoal]:
    """按权重分配步数/成本：每叶至少 1 步（预算够时），总和不超。"""
    count = len(leaves)
    if count == 0:
        return leaves
    weights = [max(s.weight, 0.1) for s in leaves]
    total_weight = sum(weights)
    if max_steps >= count:
        steps = [1] * count
        remaining = max_steps - count
        # 剩余步数按权重最大余数法分配（重试/自检余量）。
        quotas = [remaining * w / total_weight for w in weights]
        floors = [int(q) for q in quotas]
        for i, extra in enumerate(floors):
            steps[i] += extra
        leftover = remaining - sum(floors)
        ranked = sorted(range(count),
                        key=lambda i: (-(quotas[i] - floors[i]), i))
        for i in ranked[:leftover]:
            steps[i] += 1
    else:
        # 叶子多于步数预算：前 max_steps 叶各 1 步、其余 0，
        # 计划标记不可行，运行期预算硬上限照常停机上报。
        steps = [1 if i < max_steps else 0 for i in range(count)]
    costs: list[Decimal] = []
    allocated = Decimal("0")
    for i, weight in enumerate(weights):
        if i == count - 1:
            share = max_cost - allocated
        else:
            share = (max_cost * Decimal(str(weight))
                     / Decimal(str(total_weight))).quantize(
                         Decimal("0.000001"))
            allocated += share
        costs.append(max(share, Decimal("0")))
    return [replace(leaf, budget_steps=steps[i],
                    budget_cost_usd=str(costs[i]))
            for i, leaf in enumerate(leaves)]


def _assign_acceptance(leaves: list[SubGoal],
                       acceptance: Sequence[str]) -> list[SubGoal]:
    """验收标准分派：与叶子任务文本相关者归该叶，其余归末叶。"""
    if not leaves or not acceptance:
        return leaves
    assigned: dict[str, list[str]] = {s.subgoal_id: []
                                      for s in leaves}
    for criterion in acceptance:
        target = None
        for leaf in leaves:
            if criterion and criterion in leaf.task:
                target = leaf
                break
        if target is None:
            # 关键词重叠（中文双字/英文词）最高者。
            grams = {criterion[i:i + 2]
                     for i in range(max(len(criterion) - 1, 0))}
            best_score = 0
            for leaf in leaves:
                score = sum(1 for g in grams if g in leaf.task)
                if score > best_score:
                    best_score, target = score, leaf
        assigned[(target or leaves[-1]).subgoal_id].append(criterion)
    return [replace(leaf, acceptance=tuple(assigned[leaf.subgoal_id]))
            for leaf in leaves]


def _split_groups(description: str) -> list[list[str]]:
    """描述 -> 顺序组列表（每组为并行叶子任务列表）。"""
    groups: list[list[str]] = []
    for chunk in _SEQUENCE_SPLIT_RE.split(description or ""):
        chunk = (chunk or "").strip(" ，,、")
        if len(chunk) < 2:
            continue
        leaves = [p.strip(" ，,、") for p in
                  _PARALLEL_SPLIT_RE.split(chunk)]
        leaves = [p for p in leaves if len(p) >= 2]
        # 枚举省略动词时继承首叶动词（查看A和B -> 查看B），
        # 让每叶都是可独立路由的完整指令。
        if len(leaves) > 1:
            verb = next((v for v in _LEAD_VERBS
                         if leaves[0].startswith(v)), None)
            if verb:
                leaves = [leaves[0]] + [
                    leaf if any(leaf.startswith(v)
                                for v in _LEAD_VERBS)
                    else f"{verb}{leaf}" for leaf in leaves[1:]]
        if leaves:
            groups.append(leaves)
    if not groups and (description or "").strip():
        groups = [[description.strip()]]
    # 叶子去重保序（同任务不重复烧预算）；空组剔除。
    seen: set[str] = set()
    deduped: list[list[str]] = []
    for group in groups:
        kept = []
        for task in group:
            if task not in seen:
                seen.add(task)
                kept.append(task)
        if kept:
            deduped.append(kept)
    return deduped


def _plan_from_groups(*, title: str, groups: list[list[str]],
                      acceptance: Sequence[str], max_steps: int,
                      max_cost: Decimal, source: str,
                      reused_from: str | None = None,
                      similarity: float | None = None,
                      notes: tuple[str, ...] = ()) -> GoalPlan:
    subgoals: list[SubGoal] = []
    leaves: list[SubGoal] = []
    previous_leaf_ids: tuple[str, ...] = ()
    leaf_total = sum(len(g) for g in groups)
    if leaf_total > MAX_SUBGOALS:
        raise AutonomyError(
            f"plan leaves {leaf_total} exceed cap {MAX_SUBGOALS}")
    for group_index, group in enumerate(groups, start=1):
        if len(group) > 1:
            parent_id = f"sg-{group_index}"
            subgoals.append(SubGoal(
                subgoal_id=parent_id,
                task=f"并行组 {group_index}（{len(group)} 个子任务）",
                depth=1, is_leaf=False,
                depends_on=previous_leaf_ids))
            group_leaf_ids = []
            for leaf_index, task in enumerate(group, start=1):
                leaf = SubGoal(
                    subgoal_id=f"{parent_id}.{leaf_index}", task=task,
                    depth=2, parent_id=parent_id,
                    depends_on=previous_leaf_ids,
                    weight=_complexity_weight(task))
                leaves.append(leaf)
                group_leaf_ids.append(leaf.subgoal_id)
            previous_leaf_ids = tuple(group_leaf_ids)
        else:
            leaf = SubGoal(
                subgoal_id=f"sg-{group_index}", task=group[0],
                depth=1, depends_on=previous_leaf_ids,
                weight=_complexity_weight(group[0]))
            leaves.append(leaf)
            previous_leaf_ids = (leaf.subgoal_id,)
    leaves = _allocate_budgets(leaves, max_steps=max_steps,
                               max_cost=max_cost)
    leaves = _assign_acceptance(leaves, acceptance)
    # 分组节点在前、叶子按组序插入，保持树形阅读顺序。
    ordered: list[SubGoal] = []
    leaf_iter = iter(leaves)
    group_sizes = [len(g) for g in groups]
    leaf_buffer = list(leaves)
    cursor = 0
    parents = {s.subgoal_id: s for s in subgoals}
    for group_index, size in enumerate(group_sizes, start=1):
        parent = parents.get(f"sg-{group_index}")
        if parent is not None:
            ordered.append(parent)
        ordered.extend(leaf_buffer[cursor:cursor + size])
        cursor += size
    del leaf_iter
    plan = GoalPlan(
        title=title, subgoals=tuple(ordered), max_steps=max_steps,
        max_cost_usd=str(max_cost), source=source,
        reused_from=reused_from, similarity=similarity, notes=notes)
    plan.validate()
    return plan


class HierarchicalGoalPlanner:
    """确定性自规划器：目标描述 -> 子目标树 + 依赖 + 预算分配。

    真实模型接入后只替换分解来源，预算/依赖/验收门不变。
    """

    def plan(self, goal: Any) -> GoalPlan:
        groups = _split_groups(str(getattr(goal, "description", "")))
        if not groups:
            raise AutonomyError("goal description yields no subtasks")
        try:
            max_cost = Decimal(str(getattr(goal, "max_cost_usd")))
        except InvalidOperation as exc:
            raise AutonomyError("goal max_cost_usd invalid") from exc
        return _plan_from_groups(
            title=str(getattr(goal, "title", "")),
            groups=groups,
            acceptance=tuple(getattr(goal, "acceptance", ()) or ()),
            max_steps=int(getattr(goal, "max_steps")),
            max_cost=max_cost, source="decomposed")

    def decompose(self, goal: Any) -> tuple[str, ...]:
        """兼容旧 MockGoalPlanner 接口：叶子任务拓扑序。"""
        return tuple(leaf.task
                     for leaf in self.plan(goal).execution_order())


@dataclass(frozen=True)
class SelfCheckResult:
    score: float
    completeness: float
    consistency: float
    passed: bool
    issues: tuple[str, ...] = ()
    strategy: str | None = None   # refine | alternate | None

    def to_dict(self) -> dict:
        return {
            "score": round(self.score, 3),
            "completeness": round(self.completeness, 3),
            "consistency": round(self.consistency, 3),
            "passed": self.passed, "issues": list(self.issues),
            "strategy": self.strategy,
        }


# 策略阶梯：第 1 次低分细化表述，第 2 次换方式；之后不再重试。
_STRATEGY_LADDER = ("refine", "alternate")


def apply_strategy(task: str, strategy: str) -> str:
    if strategy == "refine":
        return f"{task}（请给出完整产出，包含关键证据与明确结论）"
    if strategy == "alternate":
        return f"换一种方式完成：{task}，先列证据再下结论"
    raise AutonomyError(f"unknown self-check strategy {strategy!r}")


class StepSelfChecker:
    """步产出质量自评：完整性（产出/摘要/审计/验收标记）+
    一致性（与成功状态矛盾的措辞、与上一步产出雷同）。

    自检只决定是否换策略重试；失败/被拦截步骤直接不通过且
    不给策略（走既有 adjust/失败上报路径），永不洗白状态。
    """

    def __init__(self, *, threshold: float =
                 DEFAULT_SELF_CHECK_THRESHOLD):
        if isinstance(threshold, bool) or not isinstance(
                threshold, (int, float)) \
                or not 0 < float(threshold) <= 1:
            raise AutonomyError("threshold must be within (0, 1]")
        self.threshold = float(threshold)

    def evaluate(self, *, task: str, status: str, output: str = "",
                 summary: str = "", audit_id: str | None = None,
                 acceptance: Sequence[str] = (),
                 previous_outputs: Sequence[str] = (),
                 attempt: int = 1) -> SelfCheckResult:
        issues: list[str] = []
        if status != "completed":
            return SelfCheckResult(
                score=0.0, completeness=0.0, consistency=0.0,
                passed=False,
                issues=(f"步骤状态 {status} 非 completed，"
                        "自检不洗白",), strategy=None)
        text = (output or "").strip()
        # 完整性：产出存在与信息量、摘要、审计、验收标记。
        completeness = 0.0
        if text:
            completeness += 0.4
            if len(text) >= 20:
                completeness += 0.2
            else:
                issues.append("产出过短，信息量不足")
        else:
            issues.append("产出为空")
        if (summary or "").strip():
            completeness += 0.1
        else:
            issues.append("缺少步骤摘要")
        if audit_id:
            completeness += 0.1
        else:
            issues.append("缺少审计记录 id")
        markers = [a for a in acceptance if a]
        if markers:
            hit = sum(1 for a in markers if a in text)
            completeness += 0.2 * hit / len(markers)
            if hit < len(markers):
                missing = [a for a in markers if a not in text]
                issues.append(
                    f"验收标记未出现在产出：{'/'.join(missing[:3])}")
        else:
            completeness += 0.2
        # 一致性：成功状态却满是失败措辞、与上一步雷同。
        consistency = 1.0
        lowered = text.casefold()
        contradictions = [w for w in _CONTRADICTION_WORDS
                          if w in lowered]
        if contradictions:
            consistency -= min(0.6, 0.2 * len(contradictions))
            issues.append(
                "产出含与成功状态矛盾的措辞："
                + "/".join(contradictions[:3]))
        if text and any(text == (prev or "").strip()
                        for prev in previous_outputs):
            consistency -= 0.4
            issues.append("产出与上一步完全雷同，疑似未真正执行")
        completeness = max(0.0, min(1.0, completeness))
        consistency = max(0.0, min(1.0, consistency))
        score = round(0.6 * completeness + 0.4 * consistency, 6)
        passed = score >= self.threshold
        strategy = None
        if not passed and 1 <= attempt <= len(_STRATEGY_LADDER):
            strategy = _STRATEGY_LADDER[attempt - 1]
        return SelfCheckResult(
            score=score, completeness=round(completeness, 6),
            consistency=round(consistency, 6), passed=passed,
            issues=tuple(issues), strategy=strategy)


@dataclass(frozen=True)
class PlanTemplate:
    template_id: str
    title: str
    description: str
    leaf_tasks: tuple[str, ...]
    groups: tuple[tuple[str, ...], ...] = ()
    source_goal_id: str | None = None
    steps_used: int = 0
    created_at: str = ""
    similarity: float | None = None

    def to_dict(self) -> dict:
        return {
            "template_id": self.template_id, "title": self.title,
            "description": self.description,
            "leaf_tasks": list(self.leaf_tasks),
            "groups": [list(g) for g in self.groups],
            "source_goal_id": self.source_goal_id,
            "steps_used": self.steps_used,
            "created_at": self.created_at,
            "similarity": self.similarity,
        }


def _unsafe_leaf(task: str) -> bool:
    lowered = task.casefold()
    return any(word in lowered for word in _UNSAFE_TEMPLATE_WORDS)


class ExperienceTemplateStore:
    """成功路径模板库：完成+审计 PASS 的目标计划沉淀与语义复用。

    与 agent_goals 同库（data/agent_state.sqlite3）。复用只借
    叶子任务序列；预算/验收按新目标重算，含写/交易意图的
    模板拒绝复用，执行仍走既有安全门。
    """

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS goal_plan_templates (
                    template_id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    groups_json TEXT NOT NULL,
                    source_goal_id TEXT, steps_used INTEGER NOT NULL,
                    created_at TEXT NOT NULL)""")
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _row_template(row: sqlite3.Row) -> PlanTemplate | None:
        try:
            groups = tuple(tuple(str(t) for t in group)
                           for group in json.loads(row["groups_json"]))
        except (ValueError, TypeError):
            return None
        groups = tuple(g for g in groups if g)
        if not groups:
            return None
        return PlanTemplate(
            template_id=row["template_id"], title=row["title"],
            description=row["description"],
            leaf_tasks=tuple(t for g in groups for t in g),
            groups=groups, source_goal_id=row["source_goal_id"],
            steps_used=row["steps_used"],
            created_at=row["created_at"])

    def record(self, *, title: str, description: str,
               plan: GoalPlan, source_goal_id: str | None = None,
               steps_used: int = 0) -> PlanTemplate:
        """沉淀成功路径；同源目标重复记录则更新，不堆重复模板。"""
        # 按 parent 聚合回顺序组（并行组保组、串行叶单组）。
        groups: list[list[str]] = []
        seen_parents: dict[str, list[str]] = {}
        for leaf in plan.leaves():
            if leaf.parent_id:
                bucket = seen_parents.setdefault(leaf.parent_id, [])
                if not bucket:
                    groups.append(bucket)
                bucket.append(leaf.task)
            else:
                groups.append([leaf.task])
        stamp = _now()
        with closing(self._connect()) as db:
            existing = None
            if source_goal_id:
                existing = db.execute(
                    "SELECT template_id FROM goal_plan_templates "
                    "WHERE source_goal_id=?",
                    (source_goal_id,)).fetchone()
            template_id = (existing["template_id"] if existing
                           else f"tpl-{uuid.uuid4().hex[:12]}")
            db.execute(
                "INSERT OR REPLACE INTO goal_plan_templates VALUES "
                "(?,?,?,?,?,?,?)",
                (template_id, title[:200], description[:4000],
                 json.dumps(groups, ensure_ascii=False),
                 source_goal_id, int(steps_used), stamp))
            db.commit()
        return PlanTemplate(
            template_id=template_id, title=title,
            description=description,
            leaf_tasks=tuple(t for g in groups for t in g),
            groups=tuple(tuple(g) for g in groups),
            source_goal_id=source_goal_id, steps_used=steps_used,
            created_at=stamp)

    def list(self, limit: int = 50) -> list[PlanTemplate]:
        if type(limit) is not int or not 1 <= limit <= 200:
            raise AutonomyError("limit must be within [1, 200]")
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM goal_plan_templates "
                "ORDER BY created_at DESC LIMIT ?",
                (limit,)).fetchall()
        return [t for t in (self._row_template(r) for r in rows)
                if t is not None]

    def seed_from_completed_goals(self, goal_store: Any) -> int:
        """把历史已完成目标的成功步序列导入为模板（幂等）。

        只取 status=completed（审计 PASS 才完成）的目标；每步
        取成功 attempt 的任务文本。已沉淀的源目标跳过。
        """
        seeded = 0
        known = {t.source_goal_id for t in self.list(limit=200)}
        try:
            goals = goal_store.list(limit=100)
        except Exception:
            return 0
        for goal in goals:
            if goal.status != "completed" \
                    or goal.goal_id in known:
                continue
            succeeded: dict[int, str] = {}
            for step in goal_store.steps(goal.goal_id):
                if step.get("status") == "completed":
                    succeeded[int(step["step_index"])] = step["task"]
            tasks = [succeeded[i] for i in sorted(succeeded)
                     if succeeded[i].strip()]
            if not tasks:
                continue
            groups = [[t] for t in tasks]
            stamp = _now()
            with closing(self._connect()) as db:
                db.execute(
                    "INSERT OR REPLACE INTO goal_plan_templates "
                    "VALUES (?,?,?,?,?,?,?)",
                    (f"tpl-{uuid.uuid4().hex[:12]}", goal.title[:200],
                     goal.description[:4000],
                     json.dumps(groups, ensure_ascii=False),
                     goal.goal_id, goal.steps_used, stamp))
                db.commit()
            seeded += 1
        return seeded

    def find_similar(self, *, title: str, description: str,
                     limit: int = 3,
                     exclude_source_goal_id: str | None = None,
                     ) -> list[PlanTemplate]:
        templates = [t for t in self.list(limit=200)
                     if t.source_goal_id != exclude_source_goal_id]
        if not templates:
            return []
        index = TfidfIndex([
            (t.template_id,
             f"{t.title} {t.description} {' '.join(t.leaf_tasks)}")
            for t in templates])
        by_id = {t.template_id: t for t in templates}
        query = f"{title} {description}"
        return [replace(by_id[template_id], similarity=score)
                for template_id, score in index.query(
                    query, limit=limit, min_score=0.0)
                if template_id in by_id]

    def plan_for_goal(self, goal: Any, *,
                      threshold: float =
                      DEFAULT_SIMILARITY_THRESHOLD,
                      ) -> GoalPlan | None:
        """命中相似成功路径则复用建计划，否则 None（回退自分解）。

        含写/交易意图叶子的模板拒绝复用；预算与验收按新目标
        重新分配/分派；复用不改变任何安全门。
        """
        if isinstance(threshold, bool) or not isinstance(
                threshold, (int, float)) \
                or not 0 < float(threshold) <= 1:
            raise AutonomyError("threshold must be within (0, 1]")
        candidates = self.find_similar(
            title=str(getattr(goal, "title", "")),
            description=str(getattr(goal, "description", "")),
            exclude_source_goal_id=getattr(goal, "goal_id", None))
        for candidate in candidates:
            if (candidate.similarity or 0) < threshold:
                continue
            if any(_unsafe_leaf(task)
                   for task in candidate.leaf_tasks):
                continue  # 不安全模板不复用，试下一个/回退分解
            try:
                max_cost = Decimal(str(getattr(goal, "max_cost_usd")))
            except InvalidOperation as exc:
                raise AutonomyError(
                    "goal max_cost_usd invalid") from exc
            return _plan_from_groups(
                title=str(getattr(goal, "title", "")),
                groups=[list(g) for g in candidate.groups],
                acceptance=tuple(getattr(goal, "acceptance", ())
                                 or ()),
                max_steps=int(getattr(goal, "max_steps")),
                max_cost=max_cost, source="experience_template",
                reused_from=candidate.template_id,
                similarity=candidate.similarity,
                notes=(f"复用历史成功路径「{candidate.title}」"
                       f"（{len(candidate.leaf_tasks)} 步），"
                       "预算/验收按本目标重算，执行仍走安全门。",))
        return None


__all__ = [
    "AutonomyError", "SubGoal", "GoalPlan",
    "HierarchicalGoalPlanner", "StepSelfChecker", "SelfCheckResult",
    "apply_strategy", "ExperienceTemplateStore", "PlanTemplate",
    "DEFAULT_SIMILARITY_THRESHOLD", "DEFAULT_SELF_CHECK_THRESHOLD",
    "MAX_SELF_CHECK_RETRIES_CAP", "MAX_SUBGOALS", "MAX_DEPTH",
]
