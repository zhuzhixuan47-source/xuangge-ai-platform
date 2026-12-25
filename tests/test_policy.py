import unittest

from xg_platform.policy import evaluate_action


class PolicyTests(unittest.TestCase):
    def test_low_risk_project_actions_are_allowed(self):
        self.assertTrue(evaluate_action("offline_test")["allowed"])
        self.assertTrue(evaluate_action("edit_project")["allowed"])

    def test_high_risk_actions_require_explicit_approval(self):
        self.assertFalse(evaluate_action("real_trade")["allowed"])
        self.assertTrue(evaluate_action("real_trade", explicit_approval=True)["allowed"])

    def test_unknown_actions_fail_closed(self):
        self.assertFalse(evaluate_action("run_arbitrary_command")["allowed"])


if __name__ == "__main__":
    unittest.main()
