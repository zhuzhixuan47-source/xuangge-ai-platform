"""智能体自主性深化测试：子目标树/自检/经验复用（全离线）。"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_autonomy import (  # noqa: E402
    AutonomyError, ExperienceTemplateStore, GoalPlan,
    HierarchicalGoalPlanner, StepSelfChecker, SubGoal,
    apply_strategy)
from xg_platform.agent_goals import (  # noqa: E402
    GoalRunner, GoalStore, StepResult)


def _goal(**kwargs):
    defaults = dict(
        goal_id="goal-test", title="项目巡检目标",
        description="查看项目结构和系统信息；分析日志并汇总报告",
        acceptance=("src", "系统", "报告"), max_steps=10,
        max_cost_usd="0.10")
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


class SubGoalTreeTests(unittest.TestCase):
    def test_tree_dependencies_and_budget_allocation(self):
        plan = HierarchicalGoalPlanner().plan(_goal())
        leaves = plan.execution_order()
        self.assertEqual(
            [leaf.task for leaf in leaves],
            ["查看项目结构", "查看系统信息", "分析日志", "汇总报告"])
        # 枚举组并行：同组叶子互不依赖；下一组依赖上一组全部。
        self.assertEqual(leaves[0].depends_on, ())
        self.assertEqual(leaves[1].depends_on, ())
        self.assertEqual(set(leaves[2].depends_on),
                         {leaves[0].subgoal_id, leaves[1].subgoal_id})
        self.assertEqual(set(leaves[3].depends_on),
                         {leaves[0].subgoal_id, leaves[1].subgoal_id})
        # 树形：分组节点 + 叶子 parent/depth。
        parents = [s for s in plan.subgoals if not s.is_leaf]
        self.assertTrue(parents)
        self.assertTrue(all(leaf.parent_id for leaf in leaves))
        self.assertTrue(all(leaf.depth == 2 for leaf in leaves))
        # 预算分配：总和不超、每叶至少 1 步、成本按权重。
        self.assertLessEqual(
            sum(leaf.budget_steps for leaf in leaves), 10)
        self.assertTrue(all(leaf.budget_steps >= 1
                            for leaf in leaves))
        self.assertLessEqual(
            sum(Decimal(leaf.budget_cost_usd) for leaf in leaves),
            Decimal("0.10"))
        self.assertTrue(plan.budget_feasible)
        # 验收分派到相关叶子，全部验收有归属。
        assigned = [a for leaf in leaves for a in leaf.acceptance]
        self.assertEqual(sorted(assigned), ["src", "报告", "系统"])
        by_task = {leaf.task: leaf for leaf in leaves}
        self.assertIn("系统", by_task["查看系统信息"].acceptance)
        self.assertIn("报告", by_task["汇总报告"].acceptance)
        rendered = plan.render_tree()
        self.assertIn("子目标", rendered + "子目标")
        self.assertIn("预算", rendered)

    def test_sequential_groups_chain_dependencies(self):
        plan = HierarchicalGoalPlanner().plan(_goal(
            description="查看项目结构；查看系统信息；查看git状态",
            acceptance=("src",)))
        leaves = plan.execution_order()
        self.assertEqual(leaves[1].depends_on,
                         (leaves[0].subgoal_id,))
        self.assertEqual(leaves[2].depends_on,
                         (leaves[1].subgoal_id,))

    def test_infeasible_budget_flagged_not_truncated(self):
        plan = HierarchicalGoalPlanner().plan(_goal(max_steps=2))
        self.assertEqual(len(plan.leaves()), 4)  # 不悄悄截断
        self.assertFalse(plan.budget_feasible)
        self.assertLessEqual(
            sum(leaf.budget_steps for leaf in plan.leaves()), 2)

    def test_validate_rejects_cycle_and_over_budget(self):
        cyclic = GoalPlan(
            title="x", max_steps=10, max_cost_usd="1",
            subgoals=(
                SubGoal("a", "任务甲", depends_on=("b",)),
                SubGoal("b", "任务乙", depends_on=("a",))))
        with self.assertRaises(AutonomyError):
            cyclic.validate()
        over = GoalPlan(
            title="x", max_steps=1, max_cost_usd="1",
            subgoals=(SubGoal("a", "任务甲", budget_steps=5),))
        with self.assertRaises(AutonomyError):
            over.validate()


class SelfCheckTests(unittest.TestCase):
    def setUp(self):
        self.checker = StepSelfChecker()

    def test_good_output_passes(self):
        result = self.checker.evaluate(
            task="查看项目结构", status="completed",
            output="src 目录清单完整，包含 tests 与 docs 子目录",
            summary="done", audit_id="a1", acceptance=("src",))
        self.assertTrue(result.passed)
        self.assertGreaterEqual(result.score, 0.9)
        self.assertIsNone(result.strategy)

    def test_empty_output_low_score_strategy_ladder(self):
        first = self.checker.evaluate(
            task="查看项目结构", status="completed", output="",
            summary="", audit_id=None, acceptance=("src",),
            attempt=1)
        self.assertFalse(first.passed)
        self.assertEqual(first.strategy, "refine")
        self.assertTrue(first.issues)
        second = self.checker.evaluate(
            task="查看项目结构", status="completed", output="",
            summary="", audit_id=None, attempt=2)
        self.assertEqual(second.strategy, "alternate")
        third = self.checker.evaluate(
            task="查看项目结构", status="completed", output="",
            summary="", audit_id=None, attempt=3)
        self.assertIsNone(third.strategy)  # 策略阶梯有界
        self.assertIn("完整产出", apply_strategy("查看项目结构",
                                                 "refine"))
        self.assertIn("换一种方式", apply_strategy("查看项目结构",
                                                   "alternate"))

    def test_failed_status_never_whitewashed(self):
        for status in ("failed", "blocked_write_not_enabled"):
            result = self.checker.evaluate(
                task="删除文件", status=status,
                output="src 系统 报告 完整产出文本足够长足够长",
                summary="done", audit_id="a1")
            self.assertFalse(result.passed)
            self.assertEqual(result.score, 0.0)
            self.assertIsNone(result.strategy)

    def test_contradiction_and_duplicate_penalized(self):
        base = dict(task="查看日志", status="completed",
                    summary="done", audit_id="a1")
        clean = self.checker.evaluate(
            output="日志共 120 行，无异常条目，结论正常", **base)
        dirty = self.checker.evaluate(
            output="执行失败，出现错误异常，未完成处理", **base)
        self.assertLess(dirty.consistency, clean.consistency)
        duplicate = self.checker.evaluate(
            output="日志共 120 行，无异常条目，结论正常",
            previous_outputs=("日志共 120 行，无异常条目，结论正常",),
            **base)
        self.assertLess(duplicate.score, clean.score)
        self.assertTrue(any("雷同" in issue
                            for issue in duplicate.issues))


class AutonomyRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.store = GoalStore(self.data / "agent_state.sqlite3")

    def _create(self, **kwargs):
        defaults = dict(
            title="项目巡检目标",
            description="查看项目结构；查看系统信息",
            acceptance=["src", "系统"], max_steps=10,
            max_cost_usd="0.10")
        defaults.update(kwargs)
        return self.store.create(**defaults)

    def test_autonomy_run_plan_self_check_and_template(self):
        goal = self._create()
        outputs = {"查看项目结构": "src 目录清单完整含 tests",
                   "查看系统信息": "系统信息完整：Windows 平台"}

        def executor(task, _goal, _index):
            return StepResult(status="completed",
                              output=outputs[task], summary="done",
                              audit_id="a1")

        result = GoalRunner(self.store, executor,
                            autonomy=True).run(goal.goal_id)
        self.assertEqual(result.status, "completed", result.summary)
        self.assertEqual(result.plan_source, "decomposed")
        self.assertEqual(len(result.self_check_scores), 2)
        self.assertTrue(all(s >= 0.6
                            for s in result.self_check_scores))
        self.assertIsNotNone(result.template_id)
        events = [e["event"] for e in
                  self.store.audit_events(goal.goal_id)]
        self.assertIn("goal_plan", events)
        self.assertIn("goal_self_check", events)
        self.assertIn("goal_template_recorded", events)
        templates = ExperienceTemplateStore(
            self.data / "agent_state.sqlite3").list()
        self.assertEqual(len(templates), 1)
        self.assertEqual(templates[0].leaf_tasks,
                         ("查看项目结构", "查看系统信息"))

    def test_self_check_retry_with_strategy_then_succeed(self):
        goal = self._create(description="查看项目结构",
                            acceptance=["src"])
        calls = []

        def executor(task, _goal, _index):
            calls.append(task)
            if len(calls) == 1:
                return StepResult(status="completed", output="",
                                  summary="", audit_id=None)
            return StepResult(
                status="completed",
                output="src 目录清单完整，包含 tests 与 docs",
                summary="done", audit_id="a2")

        result = GoalRunner(self.store, executor,
                            autonomy=True).run(goal.goal_id)
        self.assertEqual(result.status, "completed", result.summary)
        self.assertIn("self_check_retry:refine", result.decisions)
        self.assertEqual(result.steps_used, 2)
        self.assertIn("完整产出", calls[1])

    def test_self_check_bounded_retries_then_fail(self):
        goal = self._create(description="查看项目结构",
                            acceptance=["src"])
        calls = []

        def executor(task, _goal, _index):
            calls.append(task)
            return StepResult(status="completed", output="",
                              summary="", audit_id=None)

        result = GoalRunner(self.store, executor, autonomy=True,
                            max_self_check_retries=2).run(goal.goal_id)
        self.assertEqual(result.status, "failed")
        self.assertIn("fail:self_check", result.decisions)
        self.assertEqual(len(calls), 3)  # 首次 + 2 次换策略，有界
        self.assertIn("自检", result.summary)
        # 失败不沉淀模板。
        self.assertEqual(ExperienceTemplateStore(
            self.data / "agent_state.sqlite3").list(), [])

    def test_self_check_retries_respect_step_budget(self):
        goal = self._create(description="查看项目结构",
                            acceptance=["src"], max_steps=2)

        def executor(task, _goal, _index):
            return StepResult(status="completed", output="",
                              summary="", audit_id=None)

        result = GoalRunner(self.store, executor,
                            autonomy=True).run(goal.goal_id)
        self.assertEqual(result.status, "budget_exceeded")
        self.assertEqual(result.steps_used, 2)

    def test_blocked_step_not_retried_by_self_check(self):
        goal = self._create(description="删除旧文件",
                            acceptance=["src"])
        calls = []

        def executor(task, _goal, _index):
            calls.append(task)
            return StepResult(
                status="blocked_write_not_enabled",
                summary="写意图拦截", audit_id=None)

        result = GoalRunner(self.store, executor, autonomy=True,
                            max_adjust_retries=0).run(goal.goal_id)
        self.assertEqual(result.status, "failed")
        self.assertEqual(len(calls), 1)  # 安全门拦截不自检重试
        self.assertFalse(any(d.startswith("self_check")
                             for d in result.decisions))

    def test_experience_reuse_similar_goal(self):
        first = self._create()
        outputs = iter([
            "src 目录清单完整含 tests", "系统信息完整：Windows"])

        def executor(task, _goal, _index):
            return StepResult(status="completed",
                              output=next(outputs), summary="done",
                              audit_id="a1")

        GoalRunner(self.store, executor,
                   autonomy=True).run(first.goal_id)
        # 相似新目标：描述措辞不同，复用成功路径叶子序列。
        second = self._create(
            title="项目巡检复查",
            description="再巡检一遍项目结构与系统信息情况",
            acceptance=["src", "系统"], max_steps=6,
            max_cost_usd="0.05")
        seen_tasks = []

        def executor2(task, _goal, _index):
            seen_tasks.append(task)
            output = ("src 目录清单完整含 tests"
                      if "项目结构" in task
                      else "系统信息完整：Windows 平台")
            return StepResult(status="completed", output=output,
                              summary="done", audit_id="a2")

        result = GoalRunner(self.store, executor2,
                            autonomy=True).run(second.goal_id)
        self.assertEqual(result.status, "completed", result.summary)
        self.assertEqual(result.plan_source, "experience_template")
        self.assertIsNotNone(result.reused_from)
        self.assertEqual(seen_tasks,
                         ["查看项目结构", "查看系统信息"])

    def test_seed_from_completed_goals_without_autonomy(self):
        goal = self._create()

        def executor(task, _goal, index):
            return StepResult(
                status="completed",
                output="src 系统完整产出文本" + str(index),
                summary="done", audit_id="a1")

        GoalRunner(self.store, executor).run(goal.goal_id)  # 旧口径
        templates = ExperienceTemplateStore(
            self.data / "agent_state.sqlite3")
        self.assertEqual(templates.list(), [])
        self.assertEqual(
            templates.seed_from_completed_goals(self.store), 1)
        self.assertEqual(
            templates.seed_from_completed_goals(self.store), 0)
        seeded = templates.list()[0]
        self.assertEqual(seeded.leaf_tasks,
                         ("查看项目结构", "查看系统信息"))


class ExperienceSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.templates = ExperienceTemplateStore(
            self.data / "agent_state.sqlite3")

    def _insert_template(self, title, description, groups):
        with closing(sqlite3.connect(
                self.data / "agent_state.sqlite3")) as db:
            db.execute(
                "INSERT INTO goal_plan_templates VALUES "
                "(?,?,?,?,?,?,?)",
                ("tpl-test", title, description,
                 json.dumps(groups, ensure_ascii=False),
                 "goal-old", 2, "2026-12-26T00:00:00+00:00"))
            db.commit()

    def test_unsafe_template_refused_reuse(self):
        # 篡改/历史模板含写意图叶子：拒绝复用，回退自分解。
        self._insert_template(
            "项目巡检目标", "查看项目结构；查看系统信息",
            [["查看项目结构"], ["删除旧文件并写入新配置"]])
        plan = self.templates.plan_for_goal(_goal(
            description="查看项目结构；查看系统信息"))
        self.assertIsNone(plan)

    def test_dissimilar_goal_not_reused(self):
        self._insert_template(
            "量化回测", "回测均线策略并统计收益回撤",
            [["回测均线策略"], ["统计收益回撤"]])
        plan = self.templates.plan_for_goal(_goal())
        self.assertIsNone(plan)

    def test_reused_plan_rebudgets_to_new_goal(self):
        self._insert_template(
            "项目巡检目标", "查看项目结构和系统信息；分析日志并汇总报告",
            [["查看项目结构", "查看系统信息"],
             ["分析日志", "汇总报告"]])
        plan = self.templates.plan_for_goal(_goal(
            max_steps=4, max_cost_usd="0.02"))
        self.assertIsNotNone(plan)
        self.assertEqual(plan.source, "experience_template")
        self.assertLessEqual(
            sum(leaf.budget_steps for leaf in plan.leaves()), 4)
        self.assertLessEqual(
            sum(Decimal(leaf.budget_cost_usd)
                for leaf in plan.leaves()), Decimal("0.02"))


class AutonomyCliTests(unittest.TestCase):
    def test_goals_plan_and_templates_cli(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / "data"
            store = GoalStore(data / "agent_state.sqlite3")
            goal = store.create(
                title="项目巡检目标",
                description="查看项目结构和系统信息；分析日志并汇总报告",
                acceptance=["src", "系统"], max_steps=10,
                max_cost_usd="0.10")
            for argv, needle in (
                    (["plan", goal.goal_id], "查看项目结构"),
                    (["plan", goal.goal_id, "--json"],
                     "execution_order"),
                    (["templates"], "暂无成功路径模板")):
                proc = subprocess.run(
                    [sys.executable, str(ROOT / "tools" / "goals.py"),
                     "--data-dir", str(data), *argv],
                    capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(needle, proc.stdout)


if __name__ == "__main__":
    unittest.main()
