import unittest
from pathlib import Path

from xg_platform.orchestrator import Orchestrator


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.config = Path(__file__).parents[1] / "config" / "agents.json"
        self.orchestrator = Orchestrator(self.config)

    def test_general_tasks_route_to_commander(self):
        plan = self.orchestrator.plan("拆解第一阶段", "general")
        self.assertEqual(plan["agent_id"], "commander")
        self.assertEqual(plan["status"], "ready_for_assignment")

    def test_disabled_specialists_are_not_executed(self):
        plan = self.orchestrator.plan("分析市场", "intelligence")
        self.assertEqual(plan["status"], "planned_not_executable")
        self.assertEqual(plan["reason"], "agent_not_enabled_yet")

    def test_unknown_domain_is_rejected(self):
        with self.assertRaises(ValueError):
            self.orchestrator.plan("不明任务", "unknown")


if __name__ == "__main__":
    unittest.main()
