"""Tool expansion + human write-approval gate tests (offline)."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xg_platform.agent_runtime import AgentRuntime
from xg_platform.extended_readonly_handlers import (
    git_status, grep_files, search_files, system_info,
)
from xg_platform.project_readonly_handlers import (
    PROJECT_ROOT, ReadOnlyHandlerError,
)
from xg_platform.readonly_agent_loop import (
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway,
)
from xg_platform.tool_gateway import ToolSpec
from xg_platform.write_approval import (
    WriteApprovalError, WriteApprovalGate,
)

ROOT = Path(__file__).resolve().parents[1]


class ExtendedReadOnlyTests(unittest.TestCase):
    def test_search_and_grep_within_project(self):
        found = json.loads(search_files(
            {"pattern": "AGENT_RUNTIME.md", "path": "docs"}))
        self.assertEqual([m["path"] for m in found["matches"]],
                         ["docs/AGENT_RUNTIME.md"])
        hits = json.loads(grep_files(
            {"query": "ReadOnlyAgentLoop", "path": "src"}))
        self.assertTrue(any("readonly_agent_loop" in m["path"]
                            for m in hits["matches"]))

    def test_search_grep_escape_refused(self):
        for call in (
                lambda: search_files({"pattern": "../*.py", "path": ""}),
                lambda: search_files({"pattern": "*.py", "path": "../"}),
                lambda: grep_files({"query": "x", "path": "/etc"}),
                lambda: grep_files({"query": "x", "path": ".git"}),
                lambda: git_status({"path": ".."}),
                lambda: system_info({"path": ""})):
            with self.assertRaises(ReadOnlyHandlerError):
                call()

    def test_git_status_and_system_info_shape(self):
        status = json.loads(git_status({"path": ""}))
        self.assertIn("available", status)
        self.assertIn("entries", status)
        info = json.loads(system_info({}))
        self.assertIn("python_version", info)
        self.assertIn("cpu_count", info)


class WriteApprovalGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "docs").mkdir()
        (self.root / "docs" / "note.md").write_text(
            "old line\n", encoding="utf-8")
        self.db = self.root / "approvals.sqlite3"
        self.gate = WriteApprovalGate(
            root=self.root, db_path=self.db, enabled=True)

    def submit(self, **overrides):
        args = dict(agent_id="engineering", path="docs/note.md",
                    content="new line\n", summary="更新说明")
        args.update(overrides)
        return self.gate.submit(**args)

    def test_disabled_gate_refuses_everything(self):
        gate = WriteApprovalGate(root=self.root, db_path=self.db)
        with self.assertRaises(WriteApprovalError):
            gate.submit(agent_id="engineering", path="docs/note.md",
                        content="x\n")
        req = self.submit()
        with self.assertRaises(WriteApprovalError):
            gate.decide(req["request_id"], approve=True, decided_by="Cameron")
        with self.assertRaises(WriteApprovalError):
            gate.execute(req["request_id"])
        self.assertEqual(
            (self.root / "docs" / "note.md").read_text(encoding="utf-8"),
            "old line\n")

    def test_diff_preview_and_unapproved_never_executes(self):
        req = self.submit()
        self.assertEqual(req["status"], "pending")
        self.assertIn("-old line", req["diff_preview"])
        self.assertIn("+new line", req["diff_preview"])
        with self.assertRaises(WriteApprovalError):
            self.gate.execute(req["request_id"])
        self.assertEqual(
            (self.root / "docs" / "note.md").read_text(encoding="utf-8"),
            "old line\n")

    def test_approved_executes_once_with_audit(self):
        req = self.submit()
        decided = self.gate.decide(
            req["request_id"], approve=True, decided_by="Cameron")
        self.assertEqual(decided["status"], "approved")
        result = self.gate.execute(req["request_id"])
        self.assertEqual(result["status"], "executed")
        self.assertEqual(
            (self.root / "docs" / "note.md").read_text(encoding="utf-8"),
            "new line\n")
        with self.assertRaises(WriteApprovalError):  # one-shot replay
            self.gate.execute(req["request_id"])
        with closing(sqlite3.connect(self.db)) as db:
            events = [row[0] for row in db.execute(
                "SELECT event FROM write_audit ORDER BY at, rowid")]
        self.assertEqual(events, ["submitted", "approved", "execute_started", "executed",
                                  "execute_refused"])

    def test_rejected_never_executes(self):
        req = self.submit()
        self.gate.decide(req["request_id"], approve=False,
                         decided_by="Cameron")
        with self.assertRaises(WriteApprovalError):
            self.gate.execute(req["request_id"])
        self.assertEqual(
            (self.root / "docs" / "note.md").read_text(encoding="utf-8"),
            "old line\n")

    def test_expired_approval_and_decision_refused(self):
        past = datetime.now(timezone.utc) - timedelta(hours=2)
        req = self.submit(now=past)
        with self.assertRaises(WriteApprovalError):
            self.gate.decide(req["request_id"], approve=True,
                             decided_by="Cameron")
        self.assertEqual(self.gate.get(req["request_id"])["status"],
                         "expired")
        req2 = self.submit(now=past)
        self.gate.decide(req2["request_id"], approve=True,
                         decided_by="Cameron",
                         now=past + timedelta(minutes=30))
        with self.assertRaises(WriteApprovalError):
            self.gate.execute(req2["request_id"])
        self.assertEqual(self.gate.get(req2["request_id"])["status"],
                         "expired")

    def test_stale_target_and_escape_refused(self):
        req = self.submit()
        self.gate.decide(req["request_id"], approve=True,
                         decided_by="Cameron")
        (self.root / "docs" / "note.md").write_text(
            "changed meanwhile\n", encoding="utf-8")
        with self.assertRaises(WriteApprovalError):
            self.gate.execute(req["request_id"])
        for bad in ("../escape.md", ".env", "docs/.hidden.md",
                    "secrets/key.md", "docs/run.exe", "/abs.md"):
            with self.assertRaises(WriteApprovalError, msg=bad):
                self.submit(path=bad)

    def test_new_file_create_after_approval(self):
        req = self.submit(path="docs/created.md", content="hello\n")
        self.assertIn("+hello", req["diff_preview"])
        self.gate.decide(req["request_id"], approve=True,
                         decided_by="Cameron")
        self.gate.execute(req["request_id"])
        self.assertEqual(
            (self.root / "docs" / "created.md").read_text(encoding="utf-8"),
            "hello\n")

    def test_approvals_cli_list_show_approve(self):
        req = self.submit()
        cli = [sys.executable, str(ROOT / "tools" / "approvals.py"),
               "--db", str(self.db)]
        listed = subprocess.run(cli + ["list"], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn(req["request_id"], listed.stdout)
        shown = subprocess.run(cli + ["show", req["request_id"]],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertIn("+new line", shown.stdout)
        approved = subprocess.run(cli + ["approve", req["request_id"]],
                                  capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(approved.returncode, 0, approved.stderr)
        self.assertEqual(self.gate.get(req["request_id"])["status"],
                         "approved")


class WriteToolLoopTests(unittest.TestCase):
    """Loop-level: write tool default-blocked; approved request executes."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        td = Path(self.temp.name)
        registry = td / "agents.json"
        registry.write_text(json.dumps({"schema_version": 1, "agents": [
            {"id": "commander", "name": "总指挥", "enabled": True,
             "mode": "orchestrator", "permissions": ["task.route"]},
            {"id": "engineering", "name": "研发工程", "enabled": True,
             "mode": "specialist",
             "permissions": ["project.read", "project.write"]},
            {"id": "safety_supervisor", "name": "安全监督", "enabled": True,
             "mode": "policy", "permissions": ["task.review"]},
        ]}), encoding="utf-8")
        self.runtime = AgentRuntime(registry)
        self.audit = td / "audit.sqlite3"
        # Approval queue + target live under the real project root for
        # the subprocess handler; unique names, cleaned up afterwards.
        self.tag = uuid.uuid4().hex[:12]
        # Handler only accepts the canonical queue path (security audit
        # A-04); use it and clean up only this test's own request rows.
        self.db_relative = "data/approvals.sqlite3"
        self.db_existed = (PROJECT_ROOT / self.db_relative).exists()
        self.target_relative = f"data/approval_write_test_{self.tag}.md"
        self.addCleanup(self._cleanup_project_files)
        self.gate = WriteApprovalGate(
            root=PROJECT_ROOT, db_path=PROJECT_ROOT / self.db_relative,
            enabled=True)

    def _cleanup_project_files(self):
        (PROJECT_ROOT / self.target_relative).unlink(missing_ok=True)
        db_path = PROJECT_ROOT / self.db_relative
        if db_path.exists():
            with closing(sqlite3.connect(db_path)) as db:
                db.execute(
                    "DELETE FROM write_requests WHERE path = ?",
                    (self.target_relative,))
                db.commit()
            if not self.db_existed:
                db_path.unlink(missing_ok=True)

    def make_loop(self, *, enable_write):
        gateway = create_offline_readonly_tool_gateway(
            audit_database=self.audit, agents=self.runtime.agents,
            enable_write_approval=enable_write)
        return ReadOnlyAgentLoop(
            agent_runtime=self.runtime, tool_gateway=gateway,
            enable_write_approval=enable_write)

    def run_write(self, loop, request_id):
        return loop.run(
            agent_id="engineering", task_id="w1", goal="写文件",
            tool_id="project.write_text",
            arguments={"request_id": request_id,
                       "approval_db": self.db_relative})

    def test_write_tool_blocked_by_default(self):
        req = self.gate.submit(
            agent_id="engineering", path=self.target_relative,
            content="approved content\n")
        self.gate.decide(req["request_id"], approve=True,
                         decided_by="Cameron")
        result = self.run_write(self.make_loop(enable_write=False),
                                req["request_id"])
        self.assertEqual(result.status, "blocked_write_not_enabled")
        self.assertFalse((PROJECT_ROOT / self.target_relative).exists())

    def test_unapproved_then_approved_through_loop(self):
        req = self.gate.submit(
            agent_id="engineering", path=self.target_relative,
            content="approved content\n")
        loop = self.make_loop(enable_write=True)
        denied = self.run_write(loop, req["request_id"])
        self.assertEqual(denied.status, "failed")  # handler re-checks queue
        self.assertFalse((PROJECT_ROOT / self.target_relative).exists())
        self.gate.decide(req["request_id"], approve=True,
                         decided_by="Cameron")
        done = self.run_write(loop, req["request_id"])
        self.assertEqual(done.status, "completed", done.output)
        self.assertEqual(
            (PROJECT_ROOT / self.target_relative).read_text(
                encoding="utf-8"),
            "approved content\n")
        with closing(sqlite3.connect(self.audit)) as db:
            rows = db.execute(
                "SELECT tool_id, status FROM tool_audit"
                " ORDER BY at, rowid").fetchall()
        self.assertEqual(rows, [("project.write_text", "failed"),
                                ("project.write_text", "success")])

    def test_extended_readonly_tools_through_loop(self):
        loop = self.make_loop(enable_write=False)
        result = loop.run(
            agent_id="engineering", task_id="s1", goal="搜文件",
            tool_id="project.search_files",
            arguments={"pattern": "AGENT_RUNTIME.md", "path": "docs"})
        self.assertEqual(result.status, "completed")
        self.assertIn("AGENT_RUNTIME.md", result.output)
        escape = loop.run(
            agent_id="engineering", task_id="s2", goal="越界",
            tool_id="project.grep_files",
            arguments={"query": "x", "path": "../"})
        self.assertEqual(escape.status, "failed")

    def test_write_approved_risk_reserved(self):
        with self.assertRaises(ValueError):
            ToolSpec("evil.write", "x", "project.write", "write_approved",
                     {})
        with self.assertRaises(ValueError):
            ToolSpec("project.write_text", "x", "project.read",
                     "write_approved", {})


if __name__ == "__main__":
    unittest.main()
