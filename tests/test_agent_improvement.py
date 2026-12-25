"""自我改进循环测试：复盘/策略调整/技能统计/评估报告（全离线）。"""
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_core import (  # noqa: E402
    AgentMemoryStore, MockPlanner)
from xg_platform.agent_goals import (  # noqa: E402
    GoalRunner, GoalStore, StepResult)
from xg_platform.agent_improvement import (  # noqa: E402
    ImprovementEngine, ImprovementStore, build_review,
    collect_evaluation, format_evaluation)


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dashboard = _load_dashboard()


class ImprovementTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.store = ImprovementStore(
            self.data / "agent_state.sqlite3")
        self.memory = AgentMemoryStore(
            self.data / "agent_memory.sqlite3")
        self.engine = ImprovementEngine(self.store, memory=self.memory)

    def test_review_generation_success_and_failure(self):
        ok = build_review(
            task_id="t1", kind="composite",
            category="project.list_directory", status="completed",
            verdict="PASS", summary="完成", goal="查看项目结构",
            recalled_memories=2, steps=3)
        self.assertTrue(ok.success_factors)
        self.assertFalse(ok.failure_reasons)
        self.assertTrue(ok.suggestions)
        bad = build_review(
            task_id="t2", kind="goal", category="goal",
            status="budget_exceeded", summary="步数预算耗尽",
            goal="大目标")
        self.assertTrue(any("预算" in r for r in bad.failure_reasons))
        self.assertTrue(bad.suggestions)
        audit_bad = build_review(
            task_id="t3", kind="composite", category="x",
            status="audit_failed", verdict="FAIL", summary="审计未通过")
        self.assertTrue(any("审计" in r
                            for r in audit_bad.failure_reasons))
        with self.assertRaises(ValueError):
            build_review(task_id="t", kind="nope", category="x",
                         status="completed")

    def test_review_stored_and_high_importance_memory(self):
        record = self.engine.review(
            task_id="t1", kind="skill", category="project_inspection",
            status="failed", verdict="FAIL", summary="审计未通过",
            goal="项目巡检", steps=3)
        self.assertIsNotNone(record.memory_id)
        self.assertEqual(self.store.count(), 1)
        recent = self.store.recent(5)
        self.assertEqual(recent[0].review_id, record.review_id)
        memories = self.memory.recent(5)
        self.assertEqual(len(memories), 1)
        self.assertGreaterEqual(memories[0].importance, 0.85)
        self.assertIn("review", memories[0].tags)
        self.assertIn("失败原因", memories[0].content)

    def test_category_stats_and_planner_adjustment(self):
        # 历史正常：不调整
        self.engine.review(task_id="a", kind="composite",
                           category="project.read_text",
                           status="completed", verdict="PASS")
        adj = self.engine.planner_adjustment("project.read_text")
        self.assertFalse(adj.extra_verification)
        self.assertEqual(adj.max_retries, 0)
        # 同类常失败：加验证节点 + 重试
        for i in range(3):
            self.engine.review(task_id=f"f{i}", kind="composite",
                               category="project.grep_files",
                               status="failed", summary="执行失败")
        self.engine.review(task_id="ok", kind="composite",
                           category="project.grep_files",
                           status="completed", verdict="PASS")
        stats = self.store.category_stats("project.grep_files")
        self.assertEqual(stats["runs"], 4)
        self.assertEqual(stats["successes"], 1)
        self.assertAlmostEqual(stats["failure_rate"], 0.75)
        adj = self.engine.planner_adjustment("project.grep_files")
        self.assertTrue(adj.extra_verification)
        self.assertEqual(adj.max_retries, 2)
        # 规划器据此增加 verify 节点与 execute 重试
        nodes = MockPlanner().decompose(
            goal="搜索文件", tool_id="project.grep_files",
            arguments={"query": "x"}, adjustment=adj)
        ids = [n.node_id for n in nodes]
        self.assertIn("verify", ids)
        execute = next(n for n in nodes if n.node_id == "execute")
        self.assertEqual(execute.max_retries, 2)
        summarize = next(n for n in nodes if n.node_id == "summarize")
        self.assertIn("verify", summarize.depends_on)
        # 无调整时保持三节点
        plain = MockPlanner().decompose(
            goal="查看", tool_id="project.list_directory",
            arguments={"path": ""})
        self.assertEqual([n.node_id for n in plain],
                         ["execute", "summarize", "audit"])

    def test_goal_run_auto_review(self):
        store = GoalStore(self.data / "agent_state.sqlite3")
        goal = store.create(
            title="巡检目标", description="查看项目结构",
            acceptance=["src"], max_steps=5, max_cost_usd="0.10")
        result = GoalRunner(
            store,
            lambda task, _g, _i: StepResult(
                status="completed", output="src 清单",
                summary="done", audit_id="a1"),
            memory=self.memory, improvement=self.engine).run(
                goal.goal_id)
        self.assertEqual(result.status, "completed")
        self.assertIsNotNone(result.review_id)
        reviews = self.store.recent(5)
        self.assertEqual(reviews[0].kind, "goal")
        self.assertEqual(reviews[0].status, "completed")

    def _seed_evaluation_data(self):
        state = self.data / "agent_state.sqlite3"
        with closing(sqlite3.connect(state)) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS agent_tasks (
                    task_id TEXT PRIMARY KEY, source TEXT, goal TEXT,
                    routed_agent TEXT, executor_agent TEXT,
                    tool_id TEXT, status TEXT, verdict TEXT,
                    summary TEXT, output_preview TEXT, audit_id TEXT,
                    created_at TEXT)""")
            rows = [
                ("t1", "skill:project_inspection", "completed", "PASS"),
                ("t2", "skill:project_inspection", "completed", "PASS"),
                ("t3", "skill:code_review", "failed", "FAIL"),
                ("t4", "skill:code_review", "failed", "FAIL"),
                ("t5", "skill:code_review", "completed", "PASS"),
                ("t6", "project.list_directory", "completed", "PASS"),
            ]
            for task_id, tool_id, status, verdict in rows:
                db.execute(
                    "INSERT INTO agent_tasks VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (task_id, "chat", "目标", "commander",
                     "engineering", tool_id, status, verdict,
                     "s", "", "a", "2026-12-25T20:00:00"))
            db.commit()
        goal_store = GoalStore(state)
        goal = goal_store.create(
            title="目标", description="查看", acceptance=["src"])
        goal_store.update(goal.goal_id, status="completed",
                          steps_used=4, verdict="PASS")
        self.engine.review(task_id="t3", kind="skill",
                           category="code_review", status="failed",
                           verdict="FAIL", summary="审计未通过")
        # 记忆利用率：一半被召回
        self.memory.remember("经验一", importance=0.8)
        self.memory.recall("经验一")

    def test_evaluation_report_and_skill_stats(self):
        self._seed_evaluation_data()
        report = collect_evaluation(self.data)
        self.assertTrue(report["available"])
        self.assertEqual(report["tasks"]["total"], 6)
        self.assertEqual(report["tasks"]["completed"], 4)
        self.assertAlmostEqual(report["tasks"]["success_rate"], 4 / 6,
                               places=3)
        # 审计：任务 6 条 verdict + 目标 1 条 = 7，PASS 5
        self.assertEqual(report["audit"]["verdicts"], 7)
        self.assertEqual(report["audit"]["pass"], 5)
        self.assertEqual(report["avg_steps"], 4.0)
        skills = {s["skill"]: s for s in report["skills"]}
        self.assertEqual(skills["project_inspection"]["runs"], 2)
        self.assertFalse(
            skills["project_inspection"]["needs_optimization"])
        self.assertAlmostEqual(
            skills["code_review"]["success_rate"], 1 / 3, places=3)
        self.assertTrue(skills["code_review"]["needs_optimization"])
        self.assertEqual(report["skills_needing_optimization"],
                         ["code_review"])
        self.assertGreater(report["memory"]["total"], 0)
        self.assertGreater(report["memory"]["recalls"], 0)
        self.assertIsNotNone(report["memory"]["utilization_rate"])
        self.assertEqual(report["reviews"]["total"], 1)
        text = format_evaluation(report)
        for marker in ("任务成功率", "审计通过率", "平均步数",
                       "记忆利用率", "code_review", "待优化"):
            self.assertIn(marker, text)

    def test_evaluation_empty_degrades(self):
        report = collect_evaluation(Path(self.temp.name) / "empty")
        self.assertFalse(report["available"])
        self.assertIsNone(report["tasks"]["success_rate"])
        self.assertIn("暂无数据", format_evaluation(report))

    def test_evaluate_cli_and_dashboard_section(self):
        self._seed_evaluation_data()
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "evaluate.py"),
             "--data-dir", str(self.data)],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("智能体能力评估报告", proc.stdout)
        self.assertIn("待优化", proc.stdout)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "evaluate.py"),
             "--data-dir", str(self.data), "--json"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["tasks"]["total"], 6)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "evaluate.py"),
             "--data-dir", str(self.data), "--reviews"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("改进建议", proc.stdout)
        page = dashboard.render_html(
            dashboard.collect_dashboard(self.data))
        for marker in ("自我改进评估", "任务成功率", "code_review",
                       "待优化", "最近复盘"):
            self.assertIn(marker, page)


if __name__ == "__main__":
    unittest.main()
