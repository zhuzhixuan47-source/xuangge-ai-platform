import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from xg_platform.gateway_service_host import SuspendedWorker
from xg_platform.project_readonly_gateway_service import create_project_readonly_gateway_service
from xg_platform.registry import Agent


class FakeConnection:
    def __init__(self):
        self.state = "created"


class FakeServiceApi:
    def __init__(self):
        self.calls = []
        self.worker = SuspendedWorker(5000, 50, 51)
        self.connection = None
    def _call(self, name):
        self.calls.append(name)
    def current_process_id(self):
        self._call("current_process_id")
        return 4200
    def resolve_service_sid(self):
        self._call("resolve_service_sid")
        return "S-1-5-80-111-222-333-444-555"
    def process_has_sid(self, process_id, sid):
        self._call("process_has_sid")
        return process_id == 4200 and sid == "S-1-5-80-111-222-333-444-555"
    def create_worker_suspended(self, handler_id, arguments, bootstrap):
        self._call("create_worker_suspended")
        return self.worker
    def verify_worker_suspended(self, worker):
        self._call("verify_worker_suspended")
        return worker == self.worker
    def create_kill_on_close_job(self):
        self._call("create_kill_on_close_job")
        return 60
    def assign_process_to_job(self, job_handle, process_handle):
        self._call("assign_process_to_job")
    def create_session_pipe(self, pipe_name, service_sid):
        self._call("create_session_pipe")
        return 70
    def prepare_pipe_connection(self, pipe_handle):
        self._call("prepare_pipe_connection")
        self.connection = FakeConnection()
        return self.connection
    def resume_worker(self, thread_handle):
        self._call("resume_worker")
    def connect_session_pipe(self, connection):
        self._call("connect_session_pipe")
        connection.state = "connected"
    def authenticate_pipe_peers(self, pipe_handle, connection, pipe_name, worker_pid, gateway_pid, service_sid):
        self._call("authenticate_pipe_peers")
        if connection is not self.connection or connection.state != "connected":
            raise OSError("fake peer connection mismatch")
        if (worker_pid, gateway_pid, service_sid) != (5000, 4200, "S-1-5-80-111-222-333-444-555"):
            raise OSError("fake peer identity mismatch")
        return "a" * 32
    def wait_worker_result(self, worker, timeout_seconds):
        self._call("wait_worker_result")
        return {"status": "success", "output": json.dumps({"content": "safe", "size_bytes": 4})}
    def query_job_active_processes(self, job_handle):
        self._call("query_job_active_processes")
        return 0
    def terminate_worker(self, worker):
        self._call("terminate_worker")
        return True
    def disconnect_pipe(self, connection):
        self._call("disconnect_pipe")
        connection.state = "disconnected"
        return True
    def close_pipe(self, pipe_handle, connection=None):
        self._call("close_pipe")
        return True
    def close_job(self, job_handle):
        self._call("close_job")
        return True
    def close_worker_handles(self, worker):
        self._call("close_worker_handles")
        return True


class ProjectReadonlyGatewayServiceTests(unittest.TestCase):
    def setUp(self):
        self.agent = Agent(
            id="engineering", name="Engineering", enabled=True,
            mode="specialist", permissions=("project.read",),
        )

    def test_composition_is_closed_to_exactly_three_read_only_tools(self):
        api = FakeServiceApi()
        with tempfile.TemporaryDirectory() as tmp:
            with patch("xg_platform.project_readonly_gateway_service.Win32GatewayHostAdapter") as adapter_type:
                adapter_type.return_value = api
                service = create_project_readonly_gateway_service(
                    audit_database=Path(tmp) / "audit.sqlite3",
                    agents={"engineering": self.agent},
                    project_root=Path(__file__).resolve().parents[1],
                )
        self.assertEqual(set(service.gateway.specs), {
            "project.list_directory", "project.read_text", "project.read_test_result",
        })
        self.assertEqual(set(service.gateway.handlers), set(service.gateway.specs))
        self.assertEqual(len(service.host._handlers), 3)
        self.assertEqual(set(service.host._handlers), {
            "xg_platform.project_readonly_handlers:list_directory",
            "xg_platform.project_readonly_handlers:read_text",
            "xg_platform.project_readonly_handlers:read_test_result",
        })
        self.assertEqual(api.calls, ["current_process_id", "resolve_service_sid", "process_has_sid"])

    def test_worker_creation_is_hard_disabled_by_composition_root(self):
        api = FakeServiceApi()
        with tempfile.TemporaryDirectory() as tmp:
            with patch("xg_platform.project_readonly_gateway_service.Win32GatewayHostAdapter") as adapter_type:
                adapter_type.return_value = api
                create_project_readonly_gateway_service(
                    audit_database=Path(tmp) / "audit.sqlite3",
                    agents={"engineering": self.agent},
                    project_root=Path(__file__).resolve().parents[1],
                )
        self.assertIs(adapter_type.call_args.kwargs["allow_process_creation"], False)

    def test_composition_does_not_expose_an_activation_override(self):
        with self.assertRaises(TypeError):
            create_project_readonly_gateway_service(
                audit_database="unused.sqlite3", agents={}, allow_process_creation=True,
            )

    def test_approval_audit_gateway_host_and_cleanup_compose_end_to_end_with_fake_os_api(self):
        api = FakeServiceApi()
        with tempfile.TemporaryDirectory() as tmp:
            audit = Path(tmp) / "audit.sqlite3"
            with patch("xg_platform.project_readonly_gateway_service.Win32GatewayHostAdapter") as adapter_type:
                adapter_type.return_value = api
                service = create_project_readonly_gateway_service(
                    audit_database=audit,
                    agents={"engineering": self.agent},
                    project_root=Path(__file__).resolve().parents[1],
                )
            ticket = service.gateway.issue_approval(
                agent_id="engineering", tool_id="project.read_text", arguments={"path": "README.md"},
            )
            result = service.gateway.invoke(
                ticket, agent_id="engineering", arguments={"path": "README.md"},
            )
            self.assertEqual(result.status, "success")
            self.assertEqual(json.loads(result.output), {"content": "safe", "size_bytes": 4})
            self.assertEqual(service.host.snapshot(), ())
            with closing(sqlite3.connect(audit)) as db:
                row = db.execute("SELECT status FROM tool_audit WHERE audit_id=?", (result.audit_id,)).fetchone()
            self.assertEqual(row, ("success",))
            self.assertLess(api.calls.index("create_worker_suspended"), api.calls.index("create_session_pipe"))
            self.assertLess(api.calls.index("create_session_pipe"), api.calls.index("resume_worker"))
            self.assertLess(api.calls.index("resume_worker"), api.calls.index("authenticate_pipe_peers"))
            self.assertIn("close_worker_handles", api.calls)


if __name__ == "__main__":
    unittest.main()
