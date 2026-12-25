import json
import tempfile
import unittest
from pathlib import Path

from xg_platform.agent_runtime import AgentRuntime, AgentResult
from xg_platform.collaboration import CollaborationService, SubtaskSpec


class CollaborationTests(unittest.TestCase):
    def make_registry(self, enabled=False):
        root = Path(__file__).parents[1]
        data = json.loads((root / "config" / "agents.json").read_text(encoding="utf-8"))
        for item in data["agents"]:
            if item["id"] == "engineering":
                item["enabled"] = enabled
        temp = tempfile.TemporaryDirectory()
        path = Path(temp.name) / "agents.json"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.addCleanup(temp.cleanup)
        return path

    def test_subtasks_are_dispatched_in_declared_order_and_summarized(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        service = CollaborationService(runtime)
        result = service.coordinate("T-1", "完成平台检查", [
            SubtaskSpec("S-1", "engineering", "检查目录结构", "project.read"),
            SubtaskSpec("S-2", "engineering", "检查测试覆盖", "tests.run"),
        ])
        self.assertEqual([x["subtask_id"] for x in result.subtasks], ["S-1", "S-2"])
        self.assertEqual(result.status, "planned_only")
        self.assertIn("2 个有序子任务", result.summary)
        self.assertTrue(all(x["status"] == "planned_only" for x in result.subtasks))
        self.assertFalse(result.execution_started)
        self.assertTrue(all(not x["execution_started"] for x in result.subtasks))

    def test_disabled_specialist_is_blocked_in_production_registry(self):
        runtime = AgentRuntime(self.make_registry(enabled=False))
        result = CollaborationService(runtime).coordinate("T-2", "工程任务", [
            SubtaskSpec("S-1", "engineering", "读取项目", "project.read"),
        ])
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.subtasks[0]["status"], "blocked_agent_disabled")
        self.assertFalse(result.execution_started)

    def test_capability_escalation_is_blocked(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        result = CollaborationService(runtime).coordinate("T-3", "越权测试", [
            SubtaskSpec("S-1", "engineering", "执行系统命令", "system.shell"),
        ])
        self.assertEqual(result.subtasks[0]["status"], "blocked_capability")
        self.assertFalse(result.execution_started)

    def test_policy_agent_is_never_an_executor(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        result = CollaborationService(runtime).coordinate("T-4", "安全审查", [
            SubtaskSpec("S-1", "safety_supervisor", "审查任务", "task.review"),
        ])
        self.assertEqual(result.subtasks[0]["status"], "blocked_policy_agent")
        self.assertFalse(result.execution_started)

    def test_unknown_agent_is_blocked(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        result = CollaborationService(runtime).coordinate("T-5", "未知角色", [
            SubtaskSpec("S-1", "ghost", "未知任务", "ghost.run"),
        ])
        self.assertEqual(result.subtasks[0]["status"], "blocked_unknown_agent")

    def test_unsafe_handler_outcome_is_not_accepted(self):
        class UnsafeHandler:
            def handle(self, agent, request):
                return AgentResult(agent.id, "planned_only", "fake plan",
                                   request.capability, execution_started=True)

        runtime = AgentRuntime(
            self.make_registry(enabled=True), handlers={"engineering": UnsafeHandler()}
        )
        result = CollaborationService(runtime).coordinate("T-6", "不安全结果", [
            SubtaskSpec("S-1", "engineering", "执行", "project.read"),
        ])
        self.assertEqual(result.subtasks[0]["status"], "blocked_invalid_handler_result")
        self.assertFalse(result.execution_started)

    def test_unrecognized_handler_status_is_rejected(self):
        class MisleadingHandler:
            def handle(self, agent, request):
                return AgentResult(agent.id, "completed", "claimed complete",
                                   request.capability, execution_started=False)

        runtime = AgentRuntime(
            self.make_registry(enabled=True), handlers={"engineering": MisleadingHandler()}
        )
        result = CollaborationService(runtime).coordinate("T-8", "异常状态", [
            SubtaskSpec("S-1", "engineering", "检查", "project.read"),
        ])
        self.assertEqual(result.subtasks[0]["status"], "blocked_invalid_outcome")
        self.assertIn("已丢弃", result.subtasks[0]["summary"])
        self.assertFalse(result.execution_started)

    def test_duplicate_subtask_ids_are_rejected(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        with self.assertRaises(ValueError):
            CollaborationService(runtime).coordinate("T-7", "重复ID", [
                SubtaskSpec("S-1", "engineering", "a", "project.read"),
                SubtaskSpec("S-1", "engineering", "b", "tests.run"),
            ])


if __name__ == "__main__":
    unittest.main()
