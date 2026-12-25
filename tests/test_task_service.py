import tempfile
import unittest
from pathlib import Path

from xg_platform.task_service import TaskService
from xg_platform.task_store import TaskStore


class TaskServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(__file__).parents[1]
        self.store = TaskStore(Path(self.temp.name) / "tasks.json")
        self.service = TaskService(root / "config" / "agents.json", self.store)

    def tearDown(self):
        self.temp.cleanup()

    def test_low_risk_general_task_is_approved_but_not_executed(self):
        result = self.service.submit("检查平台代码")
        self.assertEqual(result["status"], "approved_not_executed")
        self.assertEqual(result["task"]["state"], "approved")
        self.assertFalse(result["execution_started"])

    def test_high_risk_task_waits_for_explicit_approval(self):
        result = self.service.submit("进行真实交易", domain="quant", action="real_trade")
        self.assertEqual(result["status"], "awaiting_explicit_approval")
        self.assertEqual(result["task"]["state"], "pending")
        self.assertTrue(result["policy"]["requires_approval"])

    def test_high_risk_task_can_be_approved_but_never_executed_here(self):
        result = self.service.submit("真实交易", domain="general", action="payment")
        approved = self.service.approve(
            result["task"]["id"], explicit_user_confirmation=True
        )
        self.assertEqual(approved["state"], "approved")
        self.assertEqual(approved["result"], "explicitly_approved_for_planning_only")

    def test_high_risk_task_rejects_missing_confirmation(self):
        result = self.service.submit("转账", action="transfer_funds")
        with self.assertRaises(PermissionError):
            self.service.approve(result["task"]["id"], explicit_user_confirmation=False)

    def test_disabled_specialist_is_blocked(self):
        result = self.service.submit("研究市场", domain="intelligence")
        self.assertEqual(result["status"], "blocked_agent_disabled")
        self.assertEqual(result["task"]["state"], "blocked")

    def test_unknown_action_is_blocked(self):
        result = self.service.submit("执行未知动作", action="run_arbitrary_command")
        self.assertEqual(result["task"]["state"], "blocked")

    def test_audit_records_creation_and_transition(self):
        result = self.service.submit("建立备份", action="create_backup")
        events = self.store.audit_events(result["task"]["id"])
        self.assertEqual([event["event"] for event in events],
                         ["task.created", "task.state_changed"])


if __name__ == "__main__":
    unittest.main()
