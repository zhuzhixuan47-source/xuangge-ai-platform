"""智能体自我改进循环：任务复盘、策略调整、能力评估（全离线）。

闭环：复合任务/目标/技能每次运行结束自动生成复盘（成功因素/
失败原因/改进建议，规则版 Mock 分析）-> 落 task_reviews 表并以
高重要性沉淀长期记忆 -> 规划器参考同类任务历史失败率调整分解
（常失败则增加验证节点与重试）-> 技能成功率统计标记待优化 ->
评估报告聚合任务成功率/审计通过率/平均步数/技能表现/记忆利用率。

本模块只读历史、只写复盘与记忆，不执行工具、不联网、不启动
Listener/SCM，不降低任何安全门槛；复盘建议永不构成授权，
规划调整只会增加验证/重试，绝不放宽审批或能力边界。
真实模型接入后可替换复盘文本生成，统计与门控不变。
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REVIEW_KINDS = frozenset({"composite", "goal", "skill"})
# 技能待优化阈值：样本足够且成功率偏低才标记，避免小样本误报。
SKILL_MIN_RUNS = 2
SKILL_LOW_SUCCESS_RATE = 0.6
# 规划调整阈值：同类任务至少 2 次且失败率过半 -> 加验证节点。
ADJUST_MIN_RUNS = 2
ADJUST_FAILURE_RATE = 0.5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ReviewRecord:
    review_id: str
    task_id: str
    kind: str                  # composite | goal | skill
    category: str              # tool_id / skill name / goal 等分类键
    status: str
    verdict: str | None
    success_factors: tuple[str, ...]
    failure_reasons: tuple[str, ...]
    suggestions: tuple[str, ...]
    summary: str
    memory_id: str | None = None
    created_at: str = ""

    def to_dict(self) -> dict:
        return {
            "review_id": self.review_id, "task_id": self.task_id,
            "kind": self.kind, "category": self.category,
            "status": self.status, "verdict": self.verdict,
            "success_factors": list(self.success_factors),
            "failure_reasons": list(self.failure_reasons),
            "suggestions": list(self.suggestions),
            "summary": self.summary, "memory_id": self.memory_id,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class PlannerAdjustment:
    """规划器参考历史复盘的调整：只加验证/重试，不放宽边界。"""
    category: str
    runs: int
    failures: int
    failure_rate: float
    extra_verification: bool = False
    max_retries: int = 0
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "category": self.category, "runs": self.runs,
            "failures": self.failures,
            "failure_rate": round(self.failure_rate, 4),
            "extra_verification": self.extra_verification,
            "max_retries": self.max_retries, "note": self.note,
        }


_FAILURE_HINTS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("budget", "预算"),
     "预算（步数/成本）耗尽，任务未跑完",
     "拆小目标或调高预算上限后重跑；优先执行高价值子任务"),
    (("acceptance", "验收"),
     "验收标准未在产出中命中",
     "把验收标记写得更具体，或在子任务中显式产出验收证据"),
    (("audit", "审计"),
     "审计复核未通过（产出/审计记录/验收标记缺失）",
     "执行后增加验证步骤，确认产出非空且审计记录齐全再汇总"),
    (("blocked", "not_enabled", "未启用", "拒绝", "denied"),
     "被安全门拦截（能力未启用或审批未通过）",
     "确认所需能力已显式开启；写操作走审批门，不要绕过"),
    (("timeout", "超时"),
     "执行超时",
     "缩小单步范围或拆分任务，降低单步耗时"),
    (("planned_not_executable", "只规划"),
     "执行器未启用，任务只规划未执行",
     "开启会话级只读执行器后再跑"),
)


def build_review(*, task_id: str, kind: str, category: str,
                 status: str, verdict: str | None = None,
                 summary: str = "", goal: str = "",
                 recalled_memories: int = 0,
                 steps: int | None = None) -> ReviewRecord:
    """规则版复盘生成（Mock 分析，确定性）。"""
    if kind not in REVIEW_KINDS:
        raise ValueError(f"unknown review kind {kind!r}")
    succeeded = status == "completed"
    factors: list[str] = []
    reasons: list[str] = []
    suggestions: list[str] = []
    text = f"{status} {summary}".casefold()
    if succeeded:
        factors.append("任务完成且状态为 completed")
        if verdict == "PASS":
            factors.append("审计员复核 PASS，验收证据齐全")
        if recalled_memories:
            factors.append(
                f"召回 {recalled_memories} 条历史记忆辅助执行")
        if steps:
            factors.append(f"共 {steps} 步内完成，未触发预算上限")
        suggestions.append("保持当前分解方式；同类任务可复用本次经验记忆")
        if not recalled_memories:
            suggestions.append("本次未召回记忆，后续同类任务可参考本复盘")
    else:
        matched = False
        for keywords, reason, suggestion in _FAILURE_HINTS:
            if any(k in text for k in keywords):
                reasons.append(reason)
                suggestions.append(suggestion)
                matched = True
        if verdict == "FAIL" and not any(
                "审计" in r for r in reasons):
            reasons.append("审计员复核 FAIL")
            suggestions.append("执行后增加验证步骤，确认验收证据齐全")
        if not matched and not reasons:
            reasons.append(f"任务未完成（status={status}）")
            suggestions.append(
                "复查子任务分解与工具参数；同类任务增加验证步骤")
        if recalled_memories:
            factors.append(
                f"已召回 {recalled_memories} 条记忆但仍未完成，"
                "经验可能不适用")
        suggestions.append("同类任务规划时增加验证节点并允许一次重试")
    # 去重保序
    def dedupe(items: list[str]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(items))
    label = {"composite": "复合任务", "goal": "目标",
             "skill": "技能"}[kind]
    head = f"{label}「{goal[:80] or category}」复盘：{status}"
    if verdict:
        head += f"，审计 {verdict}"
    return ReviewRecord(
        review_id=f"review-{uuid.uuid4().hex[:12]}",
        task_id=task_id, kind=kind, category=category or kind,
        status=status, verdict=verdict,
        success_factors=dedupe(factors),
        failure_reasons=dedupe(reasons),
        suggestions=dedupe(suggestions),
        summary=head + "。" + (summary[:300] if summary else ""),
        created_at=_now())


class ImprovementStore:
    """复盘持久化（与 agent_tasks/agent_goals 同库 agent_state）。"""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS task_reviews (
                    review_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
                    kind TEXT NOT NULL, category TEXT NOT NULL,
                    status TEXT NOT NULL, verdict TEXT,
                    success_factors_json TEXT NOT NULL,
                    failure_reasons_json TEXT NOT NULL,
                    suggestions_json TEXT NOT NULL,
                    summary TEXT NOT NULL, memory_id TEXT,
                    created_at TEXT NOT NULL)
            """)
            db.commit()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def save(self, record: ReviewRecord) -> ReviewRecord:
        with closing(self._connect()) as db:
            db.execute(
                "INSERT OR REPLACE INTO task_reviews VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?)",
                (record.review_id, record.task_id, record.kind,
                 record.category, record.status, record.verdict,
                 json.dumps(list(record.success_factors),
                            ensure_ascii=False),
                 json.dumps(list(record.failure_reasons),
                            ensure_ascii=False),
                 json.dumps(list(record.suggestions),
                            ensure_ascii=False),
                 record.summary[:2000], record.memory_id,
                 record.created_at or _now()))
            db.commit()
        return record

    @staticmethod
    def _row(row: sqlite3.Row) -> ReviewRecord:
        return ReviewRecord(
            review_id=row["review_id"], task_id=row["task_id"],
            kind=row["kind"], category=row["category"],
            status=row["status"], verdict=row["verdict"],
            success_factors=tuple(json.loads(
                row["success_factors_json"])),
            failure_reasons=tuple(json.loads(
                row["failure_reasons_json"])),
            suggestions=tuple(json.loads(row["suggestions_json"])),
            summary=row["summary"], memory_id=row["memory_id"],
            created_at=row["created_at"])

    def recent(self, limit: int = 10) -> list[ReviewRecord]:
        if not 1 <= limit <= 100:
            raise ValueError("limit must be within [1, 100]")
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT * FROM task_reviews ORDER BY created_at DESC, "
                "review_id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row(r) for r in rows]

    def category_stats(self, category: str) -> dict:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT COUNT(*) AS runs, "
                "SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) "
                "AS successes FROM task_reviews WHERE category=?",
                (category,)).fetchone()
        runs = int(row["runs"] or 0)
        successes = int(row["successes"] or 0)
        return {"category": category, "runs": runs,
                "successes": successes, "failures": runs - successes,
                "success_rate": (successes / runs) if runs else None,
                "failure_rate": ((runs - successes) / runs)
                if runs else None}

    def count(self) -> int:
        with closing(self._connect()) as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM task_reviews").fetchone()[0])


class ImprovementEngine:
    """复盘生成 + 高重要性记忆沉淀 + 规划调整建议。"""

    def __init__(self, store: ImprovementStore, memory: Any = None):
        self.store = store
        self.memory = memory

    def review(self, *, task_id: str, kind: str, category: str,
               status: str, verdict: str | None = None,
               summary: str = "", goal: str = "",
               recalled_memories: int = 0,
               steps: int | None = None,
               memory_namespace: str = "shared") -> ReviewRecord:
        record = build_review(
            task_id=task_id, kind=kind, category=category,
            status=status, verdict=verdict, summary=summary,
            goal=goal, recalled_memories=recalled_memories,
            steps=steps)
        memory_id = None
        if self.memory is not None:
            parts = [record.summary]
            if record.success_factors:
                parts.append("成功因素：" + "；".join(
                    record.success_factors))
            if record.failure_reasons:
                parts.append("失败原因：" + "；".join(
                    record.failure_reasons))
            parts.append("改进建议：" + "；".join(record.suggestions))
            stored = self.memory.remember(
                "\n".join(parts),
                tags=["review", kind, category,
                      "success" if status == "completed" else "failure"],
                importance=0.85 if status == "completed" else 0.9,
                source=f"review:{task_id}",
                namespace=memory_namespace)
            memory_id = stored.memory_id
        from dataclasses import replace
        return self.store.save(replace(record, memory_id=memory_id))

    def planner_adjustment(self, category: str) -> PlannerAdjustment:
        """同类任务常失败 -> 增加验证节点与重试（只收紧不放宽）。"""
        stats = self.store.category_stats(category)
        runs, failures = stats["runs"], stats["failures"]
        rate = stats["failure_rate"] or 0.0
        if runs >= ADJUST_MIN_RUNS and rate >= ADJUST_FAILURE_RATE:
            retries = 2 if runs >= 4 and rate >= 0.75 else 1
            return PlannerAdjustment(
                category=category, runs=runs, failures=failures,
                failure_rate=rate, extra_verification=True,
                max_retries=retries,
                note=(f"同类任务 {runs} 次失败 {failures} 次"
                      f"（失败率 {rate:.0%}），规划增加验证节点"
                      f"并允许 {retries} 次重试"))
        return PlannerAdjustment(
            category=category, runs=runs, failures=failures,
            failure_rate=rate,
            note="历史表现正常，保持标准分解" if runs
            else "暂无历史复盘，保持标准分解")


# ------------------------------------------------------------ 评估报告
def _ro_rows(db_path: Path, query: str) -> list[dict] | None:
    if not db_path.is_file():
        return None
    try:
        with closing(sqlite3.connect(
                Path(db_path).expanduser().resolve()
                    .as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute(query)]
    except sqlite3.Error:
        return None


def _rate(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def collect_evaluation(data_dir: str | Path) -> dict:
    """聚合能力评估；缺失/损坏数据源降级为 None/空，不崩溃。"""
    data_dir = Path(data_dir)
    state_db = data_dir / "agent_state.sqlite3"
    tasks = _ro_rows(
        state_db,
        "SELECT status, verdict, tool_id FROM agent_tasks") or []
    goals = _ro_rows(
        state_db,
        "SELECT status, verdict, steps_used FROM agent_goals") or []
    reviews = _ro_rows(
        state_db,
        "SELECT kind, category, status, verdict, summary, created_at "
        "FROM task_reviews ORDER BY created_at DESC LIMIT 10") or []
    review_total_rows = _ro_rows(
        state_db, "SELECT COUNT(*) AS n FROM task_reviews")
    memories = _ro_rows(
        data_dir / "agent_memory.sqlite3",
        "SELECT access_count, importance FROM agent_memories") or []

    task_total = len(tasks)
    task_success = sum(1 for t in tasks if t["status"] == "completed")
    verdicts = [t["verdict"] for t in tasks if t["verdict"]]
    verdicts += [g["verdict"] for g in goals if g["verdict"]]
    audit_pass = sum(1 for v in verdicts if v == "PASS")
    goal_steps = [int(g["steps_used"] or 0) for g in goals
                  if int(g["steps_used"] or 0) > 0]
    avg_steps = round(sum(goal_steps) / len(goal_steps), 2) \
        if goal_steps else None

    skill_map: dict[str, dict] = {}
    for task in tasks:
        tool_id = task.get("tool_id") or ""
        if not tool_id.startswith("skill:"):
            continue
        name = tool_id.split(":", 1)[1]
        entry = skill_map.setdefault(
            name, {"skill": name, "runs": 0, "successes": 0})
        entry["runs"] += 1
        if task["status"] == "completed":
            entry["successes"] += 1
    skills = []
    for entry in sorted(skill_map.values(), key=lambda e: e["skill"]):
        rate = _rate(entry["successes"], entry["runs"])
        entry = {**entry, "success_rate": rate,
                 "needs_optimization": bool(
                     entry["runs"] >= SKILL_MIN_RUNS
                     and rate is not None
                     and rate < SKILL_LOW_SUCCESS_RATE)}
        skills.append(entry)

    memory_total = len(memories)
    memory_accessed = sum(
        1 for m in memories if int(m["access_count"] or 0) > 0)
    memory_recalls = sum(int(m["access_count"] or 0) for m in memories)
    return {
        "available": bool(tasks or goals or reviews or memories),
        "tasks": {
            "total": task_total, "completed": task_success,
            "success_rate": _rate(task_success, task_total),
        },
        "goals": {
            "total": len(goals),
            "completed": sum(1 for g in goals
                             if g["status"] == "completed"),
            "avg_steps": avg_steps,
        },
        "audit": {
            "verdicts": len(verdicts), "pass": audit_pass,
            "pass_rate": _rate(audit_pass, len(verdicts)),
        },
        "avg_steps": avg_steps,
        "skills": skills,
        "skills_needing_optimization": [
            s["skill"] for s in skills if s["needs_optimization"]],
        "memory": {
            "total": memory_total, "accessed": memory_accessed,
            "recalls": memory_recalls,
            "utilization_rate": _rate(memory_accessed, memory_total),
        },
        "reviews": {
            "total": int(review_total_rows[0]["n"])
            if review_total_rows else 0,
            "recent": reviews,
        },
    }


def format_evaluation(report: dict) -> str:
    def pct(value: float | None) -> str:
        return "暂无数据" if value is None else f"{value:.1%}"

    lines = [
        "智能体能力评估报告（离线统计，Mock 驱动）",
        f"任务成功率：{pct(report['tasks']['success_rate'])}"
        f"（{report['tasks']['completed']}/{report['tasks']['total']}）",
        f"审计通过率：{pct(report['audit']['pass_rate'])}"
        f"（{report['audit']['pass']}/{report['audit']['verdicts']}）",
        f"目标平均步数：{report['avg_steps'] if report['avg_steps'] is not None else '暂无数据'}"
        f"（目标 {report['goals']['completed']}/"
        f"{report['goals']['total']} 已完成）",
        f"记忆利用率：{pct(report['memory']['utilization_rate'])}"
        f"（{report['memory']['accessed']}/{report['memory']['total']} "
        f"条被召回，共召回 {report['memory']['recalls']} 次）",
        f"复盘记录：{report['reviews']['total']} 条",
        "技能表现：",
    ]
    if report["skills"]:
        for skill in report["skills"]:
            mark = " ⚠ 待优化" if skill["needs_optimization"] else ""
            lines.append(
                f"  {skill['skill']}：成功率 "
                f"{pct(skill['success_rate'])}"
                f"（{skill['successes']}/{skill['runs']}）{mark}")
    else:
        lines.append("  暂无技能运行记录")
    if report["reviews"]["recent"]:
        lines.append("最近复盘：")
        for review in report["reviews"]["recent"][:5]:
            lines.append(
                f"  [{review['kind']}/{review['category']}] "
                f"{review['status']} {review['summary'][:100]}")
    return "\n".join(lines)
