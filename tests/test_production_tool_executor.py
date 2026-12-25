import tempfile
import unittest
from pathlib import Path

from xg_platform.isolated_worker import HandlerRef, WorkerError, WorkerTimeoutError
from xg_platform.production_tool_executor import GatewayServiceHostExecutor
from xg_platform.project_readonly_gateway import create_project_readonly_gateway
from xg_platform.registry import Agent
from xg_platform.tool_gateway import ToolDeniedError


class FakeLaunch:
    request_id = "request-1"


class FakeHost:
    def __init__(self, response=None, error=None):
        self.response = response or {"status": "success", "output": "ok"}
        self.error = error
        self.calls = []
    def establish_service_identity(self):
        self.calls.append("identity")
        return (123, "S-1-5-80-123")
    def launch_worker(self, handler_id, arguments):
        self.calls.append(("launch", handler_id, arguments))
        if self.error: raise self.error
        return FakeLaunch()
    def complete_worker(self, request_id, *, timeout_seconds):
        self.calls.append(("complete", request_id, timeout_seconds))
        if self.error: raise self.error
        return self.response


class ProductionToolExecutorTests(unittest.TestCase):
    def setUp(self):
        self.handlers = {
            "project.list_directory": HandlerRef("xg_platform.project_readonly_handlers", "list_directory"),
            "project.read_text": HandlerRef("xg_platform.project_readonly_handlers", "read_text"),
            "project.read_test_result": HandlerRef("xg_platform.project_readonly_handlers", "read_test_result"),
        }

    def test_requires_explicit_service_identity_before_execution(self):
        host = FakeHost()
        executor = GatewayServiceHostExecutor(host, self.handlers)
        with self.assertRaises(WorkerError):
            executor.execute("xg_platform.project_readonly_handlers:read_text", {"path": "README.md"}, timeout_seconds=2, max_output_chars=100)
        executor.establish_service_identity()
        result = executor.execute("xg_platform.project_readonly_handlers:read_text", {"path": "README.md"}, timeout_seconds=2, max_output_chars=100)
        self.assertEqual(result.output, "ok")
        self.assertEqual(host.calls[1][0], "launch")
        self.assertEqual(host.calls[2][0], "complete")

    def test_rejects_non_production_handler(self):
        with self.assertRaises(ValueError):
            GatewayServiceHostExecutor(FakeHost(), {"echo": HandlerRef("tests.worker_handlers", "return_text")})

    def test_maps_timeout_and_failed_handler_without_leaking_error_text(self):
        class HostTimeoutError(RuntimeError):
            pass
        class HostWrapperError(RuntimeError):
            pass
        timeout = HostWrapperError("outer safe wrapper")
        timeout.__cause__ = TimeoutError("deadline")
        timeout_host = FakeHost(error=timeout)
        timeout_executor = GatewayServiceHostExecutor(timeout_host, self.handlers)
        timeout_executor.establish_service_identity()
        with self.assertRaises(WorkerTimeoutError):
            timeout_executor.execute("xg_platform.project_readonly_handlers:read_text", {"path": "README.md"}, timeout_seconds=2, max_output_chars=100)
        host = FakeHost(error=RuntimeError("outer"))
        executor = GatewayServiceHostExecutor(host, self.handlers)
        executor.establish_service_identity()
        with self.assertRaises(WorkerError):
            executor.execute("xg_platform.project_readonly_handlers:read_text", {"path": "README.md"}, timeout_seconds=2, max_output_chars=100)
        host = FakeHost(response={"status": "failed", "error_type": "ReadOnlyHandlerError", "output": ""})
        executor = GatewayServiceHostExecutor(host, self.handlers); executor.establish_service_identity()
        result = executor.execute("xg_platform.project_readonly_handlers:read_text", {"path": "README.md"}, timeout_seconds=2, max_output_chars=100)
        self.assertEqual(result.status, "failed:ReadOnlyHandlerError")
        self.assertEqual(result.output, "")

    def test_factory_builds_three_tools_and_approval_stays_capability_gated(self):
        host = FakeHost()
        agent = Agent(id="engineering", name="Engineering", enabled=True, mode="specialist", permissions=("project.read",))
        with tempfile.TemporaryDirectory() as tmp:
            gateway = create_project_readonly_gateway(host=host, audit_database=Path(tmp)/"audit.sqlite3", agents={"engineering": agent})
            self.assertEqual(set(gateway.specs), {"project.list_directory", "project.read_text", "project.read_test_result"})
            self.assertEqual(len(gateway.handlers), 3)
            ticket = gateway.issue_approval(agent_id="engineering", tool_id="project.read_text", arguments={"path": "README.md"})
            result = gateway.invoke(ticket, agent_id="engineering", arguments={"path": "README.md"})
            self.assertEqual(result.status, "success")
            self.assertEqual(host.calls[-2][0], "launch")
            self.assertEqual(host.calls[-1][0], "complete")

    def test_factory_requires_project_read_capability(self):
        host = FakeHost()
        agent = Agent(id="engineering", name="Engineering", enabled=True, mode="specialist", permissions=("project.write",))
        with tempfile.TemporaryDirectory() as tmp:
            gateway = create_project_readonly_gateway(host=host, audit_database=Path(tmp)/"audit.sqlite3", agents={"engineering": agent})
            with self.assertRaises(ToolDeniedError):
                gateway.issue_approval(agent_id="engineering", tool_id="project.read_text", arguments={"path": "README.md"})


if __name__ == "__main__": unittest.main()
