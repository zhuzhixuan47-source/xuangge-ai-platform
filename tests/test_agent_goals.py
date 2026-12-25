"""自主任务循环测试：目标/预算/验收/审计（全离线）。"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_core import AgentMemoryStore  # noqa: E402
from xg_platform.agent_goals import (  # noqa: E402
    GoalError, GoalRunner, GoalStore, MockGoalPlanner, StepResult)


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GoalLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.store = GoalStore(self.data / "agent_state.sqlite3")
        self.memory = AgentMemoryStore(
            self.data / "agent_memory.sqlite3")

    def _goal(self, **kwargs):
        defaults = dict(
            title="项目巡检目标",
            description="查看项目结构；查看系统信息",
            acceptance=["src", "系统"], max_steps=10,
            max_cost_usd="0.10")
        defaults.update(kwargs)
        return self.store.create(**defaults)

    def test_goal_completes_with_audit_and_memory(self):
        goal = self._goal()

        def executor(task, _goal, index):
            output = "src 目录清单" if index == 0 else "系统信息 ok"
            return StepResult(status="completed", output=output,
                              summary="done", audit_id=f"a{index}")

        result = GoalRunner(self.store, executor,
                            memory=self.memory).run(goal.goal_id)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.verdict, "PASS")
        self.assertEqual(result.steps_used, 2)
        self.assertEqual(result.decisions[-1], "complete")
        self.assertIsNotNone(result.stored_memory_id)
        self.assertEqual(self.memory.count(), 1)
        saved = self.store.get(goal.goal_id)
        self.assertEqual(saved.status, "completed")
        events = [e["event"] for e in
                  self.store.audit_events(goal.goal_id)]
        self.assertIn("goal_created", events)
        self.assertIn("goal_run_started", events)
        self.assertIn("goal_acceptance_review", events)
        self.assertIn("goal_run_finished", events)
        # 已完成不可重跑
        with self.assertRaises(GoalError):
            GoalRunner(self.store, executor).run(goal.goal_id)

    def test_step_budget_exceeded_stops_and_reports(self):
        goal = self._goal(max_steps=1)
        calls = []

        def executor(task, _goal, index):
            calls.append(task)
            return StepResult(status="completed", output="src 系统",
                              audit_id="a")

        result = GoalRunner(self.store, executor).run(goal.goal_id)
        self.assertEqual(result.status, "budget_exceeded")
        self.assertEqual(result.steps_used, 1)
        self.assertEqual(len(calls), 1)  # 超限后不再执行
        self.assertIn("预算", result.summary)
        self.assertEqual(self.store.get(goal.goal_id).status,
                         "budget_exceeded")
        # 调高预算后可重跑完成
        self.store.update(goal.goal_id, max_steps=10)
        result2 = GoalRunner(self.store, executor).run(goal.goal_id)
        self.assertEqual(result2.status, "completed")

    def test_cost_budget_exceeded_stops(self):
        goal = self._goal(max_cost_usd="0.001")

        def executor(task, _goal, index):
            return StepResult(status="completed", output="src 系统",
                              audit_id="a", cost_usd="0.01")

        result = GoalRunner(self.store, executor).run(goal.goal_id)
        self.assertEqual(result.status, "budget_exceeded")
        self.assertLessEqual(result.steps_used, 1)

    def test_acceptance_failure_not_completed(self):
        goal = self._goal(acceptance=["不存在的标记XYZ"])

        def executor(task, _goal, index):
            return StepResult(status="completed", output="普通产出",
                              audit_id="a")

        result = GoalRunner(self.store, executor,
                            memory=self.memory).run(goal.goal_id)
        self.assertEqual(result.status, "acceptance_failed")
        self.assertEqual(result.verdict, "FAIL")
        self.assertNotEqual(self.store.get(goal.goal_id).status,
                            "completed")
        self.assertEqual(self.memory.count(), 0)  # 不沉淀

    def test_adjust_retry_then_succeed(self):
        goal = self._goal(description="查看项目结构",
                          acceptance=["src"])
        attempts = {"n": 0}

        def executor(task, _goal, index):
            attempts["n"] += 1
            if attempts["n"] == 1:
                return StepResult(status="failed", summary="boom")
            return StepResult(status="completed", output="src 清单",
                              audit_id="a1")

        result = GoalRunner(self.store, executor).run(goal.goal_id)
        self.assertEqual(result.status, "completed")
        self.assertIn("adjust", result.decisions)
        self.assertEqual(result.steps_used, 2)

    def test_step_failure_after_adjust_reports(self):
        goal = self._goal(description="查看项目结构",
                          acceptance=["src"])

        def executor(task, _goal, index):
            return StepResult(status="blocked_write",
                              summary="写意图被拦截")

        result = GoalRunner(self.store, executor).run(goal.goal_id)
        self.assertEqual(result.status, "failed")
        self.assertIn("上报", result.summary)

    def test_validation_and_planner(self):
        with self.assertRaises(GoalError):
            self._goal(acceptance=[])
        with self.assertRaises(GoalError):
            self._goal(max_steps=999)
        with self.assertRaises(GoalError):
            self._goal(max_cost_usd="100")
        goal = self._goal()
        tasks = MockGoalPlanner().decompose(goal)
        self.assertEqual(len(tasks), 2)

    def test_cli_create_list_status_and_dashboard(self):
        def run_cli(*args):
            return subprocess.run(
                [sys.executable, str(ROOT / "tools" / "goals.py"),
                 "--data-dir", str(self.data), *args],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)

        proc = run_cli("create", "--title", "巡检目标",
                       "--description", "查看项目结构",
                       "--accept", "src", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        goal_id = json.loads(proc.stdout)["goal_id"]
        proc = run_cli("list")
        self.assertIn("巡检目标", proc.stdout)
        proc = run_cli("status", goal_id)
        self.assertIn("pending", proc.stdout)
        proc = run_cli("run", goal_id)
        self.assertIn(proc.returncode, (0, 1), proc.stderr)
        self.assertIn("决策链", proc.stdout)
        dashboard = _load_dashboard()
        page = dashboard.render_html(
            dashboard.collect_dashboard(self.data))
        self.assertIn("自主目标 GOALS", page)
        self.assertIn("巡检目标", page)


if __name__ == "__main__":
    unittest.main()
