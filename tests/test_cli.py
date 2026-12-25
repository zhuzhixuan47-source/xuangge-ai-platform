import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xg_platform.cli import main


class CliTests(unittest.TestCase):
    def test_agents_command_lists_safety_supervisor(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["agents"])
        self.assertEqual(code, 0)
        self.assertIn("safety_supervisor", output.getvalue())

    def test_plan_command_is_preview_only(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["plan", "整理研发任务", "--domain", "engineering"])
        self.assertEqual(code, 0)
        self.assertIn("planned_not_executable", output.getvalue())

    def test_submit_command_registers_task_and_uses_mock_only(self):
        with tempfile.TemporaryDirectory() as temp:
            task_path = Path(temp) / "tasks.json"
            output = io.StringIO()
            with patch("xg_platform.cli.TASKS_PATH", task_path):
                with contextlib.redirect_stdout(output):
                    code = main(["submit", "梳理项目文档"])
            rendered = output.getvalue()
            self.assertEqual(code, 0)
            self.assertIn('"provider": "mock"', rendered)
            self.assertIn('"execution_started": false', rendered)
            self.assertIn('"state": "approved"', rendered)

    def test_submit_rejects_high_risk_action_at_argument_layer(self):
        with self.assertRaises(SystemExit):
            main(["submit", "真实付款", "--action", "payment"])


if __name__ == "__main__":
    unittest.main()
