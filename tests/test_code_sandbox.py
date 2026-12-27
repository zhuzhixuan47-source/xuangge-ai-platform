"""代码执行沙箱 code.run/test.run 测试（强隔离，默认禁用）。"""
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_chat import build_chat_service, route_task  # noqa: E402
from xg_platform.agent_runtime import AgentRuntime  # noqa: E402
from xg_platform.code_sandbox import (  # noqa: E402
    CodeSandboxConfig, SandboxRejectedError, code_run, run_code_sandbox,
    run_project_test, test_run, validate_code, validate_test_path,
)
from xg_platform.readonly_agent_loop import (  # noqa: E402
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway,
)
from xg_platform.tool_gateway import ToolSpec  # noqa: E402

# R8 M4: run_* 默认禁用，执行类测试显式开启。
ENABLED = CodeSandboxConfig(enabled=True)


class StaticValidationTests(unittest.TestCase):
    def test_dangerous_code_rejected(self):
        for code in (
            "import os\nprint(os.getcwd())",
            "import subprocess",
            "import socket",
            "from os import system",
            "open('x.txt', 'w')",
            "eval('1+1')",
            "exec('print(1)')",
            "__import__('os')",
            "print(().__class__.__mro__)",
            "print('{0.__class__}'.format(()))",
            "x = getattr(1, 'real')",
            "import pathlib",
            "print(input())",
        ):
            with self.assertRaises(SandboxRejectedError, msg=code):
                validate_code(code)

    def test_allowlisted_imports_and_syntax(self):
        validate_code("import math, json\nfrom collections import Counter")
        with self.assertRaises(SandboxRejectedError):
            validate_code("def broken(:")
        with self.assertRaises(SandboxRejectedError):
            validate_code("")
        with self.assertRaises(SandboxRejectedError):
            validate_code("x = 1\n" * 1000)

    def test_test_path_whitelist(self):
        self.assertEqual(validate_test_path("tests/test_skills.py"),
                         "tests/test_skills.py")
        for path in ("../etc/passwd", "tests/../src/x.py",
                     "src/xg_platform/code_sandbox.py",
                     "tests/helper.py", "tests/test_nope_missing.py",
                     "/abs/tests/test_skills.py", "tests/test_x.txt"):
            with self.assertRaises(SandboxRejectedError, msg=path):
                validate_test_path(path)


class SandboxExecutionTests(unittest.TestCase):
    def test_normal_execution(self):
        result = run_code_sandbox(
            "import math\nprint(math.sqrt(16))\n"
            "print(sum(i * i for i in range(5)))", config=ENABLED)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["exit_code"], 0)
        self.assertIn("4.0", result["stdout"])
        self.assertIn("30", result["stdout"])

    def test_error_reported(self):
        result = run_code_sandbox("raise ValueError('boom')",
                                  config=ENABLED)
        self.assertEqual(result["status"], "error")
        self.assertIn("ValueError: boom", result["stderr"])

    def test_timeout_killed(self):
        result = run_code_sandbox("while True:\n    pass",
                                  timeout_seconds=2, config=ENABLED)
        self.assertEqual(result["status"], "timeout")
        self.assertLess(result["duration_ms"], 8000)

    def test_output_truncated(self):
        result = run_code_sandbox(
            "for i in range(100000):\n    print('x' * 100)",
            config=ENABLED)
        self.assertTrue(result["truncated"])
        self.assertLess(len(result["stdout"]), 9000)

    def test_no_filesystem_or_network_access(self):
        # open/os/socket 静态即拒，不进执行。
        with self.assertRaises(SandboxRejectedError):
            run_code_sandbox("print(open)", config=ENABLED)

    def test_timeout_bounds_validated(self):
        with self.assertRaises(SandboxRejectedError):
            run_code_sandbox("print(1)", timeout_seconds=11,
                             config=ENABLED)
        with self.assertRaises(SandboxRejectedError):
            run_code_sandbox("print(1)", timeout_seconds=0,
                             config=ENABLED)


class HandlerGateTests(unittest.TestCase):
    def test_handlers_default_not_enabled(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XG_ENABLE_CODE_SANDBOX", None)
            payload = json.loads(code_run(
                {"code": "print(1)", "timeout_seconds": 0}))
            self.assertEqual(payload["status"], "not_enabled")
            payload = json.loads(test_run(
                {"path": "tests/test_skills.py",
                 "timeout_seconds": 0}))
            self.assertEqual(payload["status"], "not_enabled")

    def test_handler_enabled_via_env(self):
        with mock.patch.dict(os.environ,
                             {"XG_ENABLE_CODE_SANDBOX": "1"}):
            payload = json.loads(code_run(
                {"code": "print(6 * 7)", "timeout_seconds": 0}))
            self.assertEqual(payload["status"], "ok")
            self.assertIn("42", payload["stdout"])

    def test_config_missing_or_corrupt_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.json"
            self.assertFalse(
                CodeSandboxConfig.from_file(missing).enabled)
            corrupt = Path(tmp) / "bad.json"
            corrupt.write_text("{nope", encoding="utf-8")
            self.assertFalse(
                CodeSandboxConfig.from_file(corrupt).enabled)
        repo_config = CodeSandboxConfig.from_file(
            ROOT / "config" / "code_sandbox.json")
        self.assertFalse(repo_config.enabled)


class TestRunTests(unittest.TestCase):
    def test_run_project_test_passes(self):
        result = run_project_test("tests/test_skills.py",
                                  config=ENABLED)
        self.assertEqual(result["status"], "passed", result)
        self.assertIn("OK", result["summary"])
        self.assertEqual(result["failures"], [])

    def test_sandboxed_risk_reserved(self):
        ToolSpec("code.run", "d", "code.run", "sandboxed", {})
        ToolSpec("test.run", "d", "tests.run", "sandboxed", {})
        for tool_id, capability in (("shell.run", "code.run"),
                                    ("code.run", "project.write"),
                                    ("project.write_text", "code.run")):
            with self.assertRaises(ValueError, msg=tool_id):
                ToolSpec(tool_id, "d", capability, "sandboxed", {})


class LoopAndChatTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name) / "data"
        self.data.mkdir(parents=True)

    def _runtime(self):
        runtime = AgentRuntime(ROOT / "config" / "agents.json")
        engineering = runtime.agents["engineering"]
        runtime.agents["engineering"] = replace(
            engineering, enabled=True,
            permissions=("project.read", "code.run", "tests.run"))
        return runtime

    def test_loop_default_blocked_and_enabled_executes(self):
        runtime = self._runtime()
        gateway = create_offline_readonly_tool_gateway(
            audit_database=self.data / "tool_audit.sqlite3",
            agents=runtime.agents)
        loop = ReadOnlyAgentLoop(agent_runtime=runtime,
                                 tool_gateway=gateway)
        blocked = loop.run(
            agent_id="engineering", task_id="t1", goal="运行代码",
            tool_id="code.run", arguments={"code": "print(1)"})
        self.assertEqual(blocked.status, "blocked_sandbox_not_enabled")
        self.assertFalse(blocked.execution_started)

        gateway2 = create_offline_readonly_tool_gateway(
            audit_database=self.data / "tool_audit2.sqlite3",
            agents=runtime.agents, enable_code_sandbox=True)
        loop2 = ReadOnlyAgentLoop(agent_runtime=runtime,
                                  tool_gateway=gateway2,
                                  enable_code_sandbox=True)
        with mock.patch.dict(os.environ,
                             {"XG_ENABLE_CODE_SANDBOX": "1"}):
            result = loop2.run(
                agent_id="engineering", task_id="t2", goal="运行代码",
                tool_id="code.run",
                arguments={"code": "print(2 + 3)"})
        self.assertEqual(result.status, "completed", result)
        payload = json.loads(result.output)
        self.assertEqual(payload["status"], "ok")
        self.assertIn("5", payload["stdout"])
        self.assertTrue(result.audit_id)

    def test_loop_enabled_but_handler_disabled(self):
        runtime = self._runtime()
        gateway = create_offline_readonly_tool_gateway(
            audit_database=self.data / "tool_audit.sqlite3",
            agents=runtime.agents, enable_code_sandbox=True)
        loop = ReadOnlyAgentLoop(agent_runtime=runtime,
                                 tool_gateway=gateway,
                                 enable_code_sandbox=True)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("XG_ENABLE_CODE_SANDBOX", None)
            result = loop.run(
                agent_id="engineering", task_id="t3", goal="跑测试",
                tool_id="test.run",
                arguments={"path": "tests/test_skills.py"})
        self.assertEqual(result.status, "completed")
        self.assertEqual(json.loads(result.output)["status"],
                         "not_enabled")
        self.assertTrue(result.audit_id)

    def test_chat_routing(self):
        routed = route_task("运行代码：print(1+1)")
        self.assertEqual(routed.tool_id, "code.run")
        self.assertEqual(routed.arguments["code"], "print(1+1)")
        routed = route_task("跑测试 tests/test_skills.py")
        self.assertEqual(routed.tool_id, "test.run")
        self.assertEqual(routed.arguments["path"],
                         "tests/test_skills.py")

        service = build_chat_service(
            root=ROOT, data_dir=self.data,
            registry_path=ROOT / "config" / "agents.json",
            enable_code_sandbox=True)
        with mock.patch.dict(os.environ,
                             {"XG_ENABLE_CODE_SANDBOX": "1"}):
            reply = service.handle_text("运行代码：print(10 * 10)")
        self.assertEqual(reply.tool_id, "code.run")
        self.assertEqual(reply.status, "completed", reply)
        self.assertIn("100", reply.output)


if __name__ == "__main__":
    unittest.main()
