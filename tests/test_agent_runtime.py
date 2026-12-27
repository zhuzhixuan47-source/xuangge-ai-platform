import json
import tempfile
import unittest
from pathlib import Path

from xg_platform.agent_runtime import AgentRuntime


class AgentRuntimeTests(unittest.TestCase):
    def make_registry(self, *, enabled=False):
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

    def test_disabled_specialist_is_blocked(self):
        runtime = AgentRuntime(self.make_registry(enabled=False))
        result = runtime.dispatch("engineering", task_id="t1", goal="检查代码")
        self.assertEqual(result.status, "blocked_agent_disabled")
        self.assertFalse(result.execution_started)

    def test_enabled_specialist_returns_plan_only(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        result = runtime.dispatch(
            "engineering", task_id="t2", goal="检查代码", capability="tests.run"
        )
        self.assertEqual(result.status, "planned_only")
        self.assertEqual(result.capability_used, "tests.run")
        self.assertIn("研发工程规划预览", result.summary)
        self.assertFalse(result.execution_started)

    def test_capability_escalation_is_blocked(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        result = runtime.dispatch(
            "engineering", task_id="t3", goal="执行任意命令",
            capability="system.shell",
        )
        self.assertEqual(result.status, "blocked_capability")
        self.assertIsNone(result.capability_used)

    def test_unknown_agent_is_blocked(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        result = runtime.dispatch("root", task_id="t4", goal="anything")
        self.assertEqual(result.status, "blocked_unknown_agent")

    def test_policy_agent_cannot_be_used_as_executor(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        result = runtime.dispatch(
            "safety_supervisor", task_id="t5", goal="执行",
            capability="task.review",
        )
        self.assertEqual(result.status, "blocked_policy_agent")

    def test_empty_task_is_rejected(self):
        runtime = AgentRuntime(self.make_registry(enabled=True))
        with self.assertRaises(ValueError):
            runtime.dispatch("engineering", task_id="t6", goal=" ")

    def test_explicit_empty_handlers_stays_empty(self):
        # GPT 审阅 P1：显式 {} 不得回退默认 SafePlanningAgent。
        runtime = AgentRuntime(self.make_registry(enabled=True), handlers={})
        self.assertEqual(runtime.handlers, {})
        result = runtime.dispatch(
            "engineering", task_id="t8", goal="检查代码", capability="tests.run"
        )
        self.assertEqual(result.status, "blocked_handler_missing")
        self.assertEqual(result.capability_used, "tests.run")
        self.assertFalse(result.execution_started)

    def test_default_handlers_plan_only_no_side_effects(self):
        # GPT 审阅 P1：默认处理器只能生成规划，不产生副作用。
        from xg_platform.agent_runtime import SafePlanningAgent

        with tempfile.TemporaryDirectory() as tmp:
            before = sorted(p.name for p in Path(tmp).iterdir())
            runtime = AgentRuntime(self.make_registry(enabled=True))
            self.assertTrue(runtime.handlers)
            self.assertTrue(all(
                isinstance(h, SafePlanningAgent) for h in runtime.handlers.values()
            ))
            result = runtime.dispatch(
                "engineering", task_id="t9", goal="检查代码",
                capability="tests.run",
            )
            after = sorted(p.name for p in Path(tmp).iterdir())
        self.assertEqual(result.status, "planned_only")
        self.assertFalse(result.execution_started)
        self.assertEqual(before, after)

    def test_explicit_empty_capability_is_rejected_not_defaulted(self):
        # GPT 审阅补充问题 5：显式空 capability 不得回退默认权限。
        runtime = AgentRuntime(self.make_registry(enabled=True))
        for bad in ("", "   ", False, 0, [], {}):
            with self.subTest(capability=repr(bad)):
                result = runtime.dispatch(
                    "engineering", task_id="t10", goal="检查代码",
                    capability=bad,
                )
                self.assertEqual(result.status, "blocked_capability")
                self.assertIsNone(result.capability_used)
                self.assertFalse(result.execution_started)

    def test_omitted_capability_uses_first_permission(self):
        # capability=None（未指定）仍按契约用首个授权能力，只规划。
        runtime = AgentRuntime(self.make_registry(enabled=True))
        result = runtime.dispatch("engineering", task_id="t11", goal="检查代码")
        self.assertEqual(result.status, "planned_only")
        self.assertIsNotNone(result.capability_used)
        self.assertFalse(result.execution_started)

    def test_invalid_handler_result_is_discarded(self):
        from xg_platform.agent_runtime import AgentResult

        class UnsafeHandler:
            def handle(self, agent, request):
                return AgentResult(agent.id, "completed", "done",
                                   request.capability, execution_started=True)

        runtime = AgentRuntime(
            self.make_registry(enabled=True), handlers={"engineering": UnsafeHandler()}
        )
        result = runtime.dispatch("engineering", task_id="t7", goal="不应执行")
        self.assertEqual(result.status, "blocked_invalid_handler_result")
        self.assertFalse(result.execution_started)


if __name__ == "__main__":
    unittest.main()
