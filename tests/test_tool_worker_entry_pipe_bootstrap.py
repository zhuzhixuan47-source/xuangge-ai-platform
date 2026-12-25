import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from xg_platform import _tool_worker_entry

SERVICE_SID = "S-1-5-80-111-222-333-444-555"


class IdentityApi:
    def resolve_account_sid(self, account_name):
        self.account_name = account_name
        return SERVICE_SID


class WorkerEntryPipeBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.original = {
            key: os.environ.get(key)
            for key in ("XG_WORKER_PIPE_NAME", "XG_GATEWAY_PID")
        }
        os.environ.pop("XG_WORKER_PIPE_NAME", None)
        os.environ.pop("XG_GATEWAY_PID", None)

    def tearDown(self):
        for key, value in self.original.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def test_absent_bootstrap_helper_does_not_connect(self):
        self.assertIsNone(_tool_worker_entry.connect_worker_pipe_from_environment())

    def test_main_rejects_direct_launch_without_bootstrap(self):
        with patch.object(_tool_worker_entry, "_main") as worker_main:
            self.assertEqual(_tool_worker_entry.main(), 30)
        worker_main.assert_not_called()

    def test_real_direct_script_launch_without_bootstrap_exits_before_handler(self):
        entry = Path(__file__).resolve().parents[1] / "src" / "xg_platform" / "_tool_worker_entry.py"
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR", "PATH", "TEMP", "TMP") if key in os.environ}
        env.pop("XG_WORKER_PIPE_NAME", None)
        env.pop("XG_GATEWAY_PID", None)
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(entry), "echo", "100"],
            input=b'{"arguments":{}}\n', capture_output=True, env=env,
            cwd=str(Path(__file__).resolve().parents[1]), timeout=5,
        )
        self.assertEqual(result.returncode, 30)
        self.assertEqual(result.stdout, b"")

    def test_partial_bootstrap_fails_closed(self):
        os.environ["XG_WORKER_PIPE_NAME"] = r"\\.\pipe\XGPlatformGateway." + "a" * 32
        with self.assertRaisesRegex(ValueError, "incomplete"):
            _tool_worker_entry.connect_worker_pipe_from_environment()

    def test_bootstrap_uses_locally_resolved_pinned_service_sid(self):
        pipe_name = r"\\.\pipe\XGPlatformGateway." + "a" * 32
        os.environ["XG_WORKER_PIPE_NAME"] = pipe_name
        os.environ["XG_GATEWAY_PID"] = "4242"
        identity = IdentityApi()
        expected = object()
        with patch("xg_platform.windows_worker_pipe_client.connect_worker_pipe_session",
                   return_value=expected) as connect:
            result = _tool_worker_entry.connect_worker_pipe_from_environment(
                identity_api=identity
            )
        self.assertIs(result, expected)
        self.assertEqual(identity.account_name, r"NT SERVICE\XGPlatformGateway")
        kwargs = connect.call_args.kwargs
        self.assertEqual(kwargs["pipe_name"], pipe_name)
        self.assertEqual(kwargs["expected_gateway_pid"], 4242)
        self.assertEqual(kwargs["service_sid"], SERVICE_SID)
        self.assertEqual(kwargs["worker_pid"], os.getpid())

    def test_main_runs_handler_only_after_session_authentication(self):
        class Session:
            def __init__(self):
                self.closed = False
            def close(self):
                self.closed = True

        session = Session()
        with (
            patch.object(_tool_worker_entry, "connect_worker_pipe_from_environment",
                         return_value=session),
            patch.object(_tool_worker_entry, "_main", return_value=0) as worker_main,
        ):
            self.assertEqual(_tool_worker_entry.main(), 0)
        worker_main.assert_called_once_with()
        self.assertTrue(session.closed)

    def test_main_closes_authenticated_session_when_handler_fails(self):
        class Session:
            closed = False
            def close(self):
                self.closed = True

        session = Session()
        with (
            patch.object(_tool_worker_entry, "connect_worker_pipe_from_environment",
                         return_value=session),
            patch.object(_tool_worker_entry, "_main", side_effect=RuntimeError("test")),
        ):
            with self.assertRaises(RuntimeError):
                _tool_worker_entry.main()
        self.assertTrue(session.closed)


if __name__ == "__main__":
    unittest.main()
