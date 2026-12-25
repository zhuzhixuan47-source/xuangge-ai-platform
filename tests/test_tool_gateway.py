import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xg_platform.registry import Agent
from xg_platform.isolated_worker import HandlerRef
from xg_platform.tool_gateway import (
    ToolAuditError, ToolDeniedError, ToolGateway, ToolSpec, ToolValidationError,
)


class ToolGatewayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(__file__).resolve().parents[1]
        self.audit = Path(self.temp.name) / "audit.sqlite3"
        self.spec = ToolSpec(
            tool_id="project.read_text", description="Read a project text resource",
            capability="project.read", risk="read_only",
            input_schema={"relative_path": "string"}, max_output_chars=64,
        )
        self.agents = {"engineering": Agent(
            id="engineering", name="Engineering", enabled=True,
            mode="specialist", permissions=("project.read",),
        )}
        self.refs = {"project.read_text": HandlerRef(
            "tests.worker_handlers", "return_text"
        )}
        self.gateway = ToolGateway(
            (self.spec,), self.refs, self.audit, agents=self.agents,
            import_root=self.root,
        )

    def tearDown(self):
        self.temp.cleanup()

    def issue(self, **overrides):
        args = {"agent_id": "engineering", "tool_id": "project.read_text",
                "arguments": {"relative_path": "README.md"}}
        args.update(overrides)
        return self.gateway.issue_approval(**args)

    def invoke(self, ticket, **overrides):
        args = {"agent_id": "engineering",
                "arguments": {"relative_path": "README.md"}}
        args.update(overrides)
        return self.gateway.invoke(ticket, **args)

    def audit_row(self, audit_id):
        with closing(sqlite3.connect(self.audit)) as db:
            return db.execute(
                "SELECT status, output_chars, finished_at FROM tool_audit WHERE audit_id=?",
                (audit_id,),
            ).fetchone()

    def test_read_only_tool_uses_worker_and_audits_success(self):
        ticket = self.issue()
        result = self.invoke(ticket)
        self.assertEqual((result.status, result.output), ("success", "hello:README.md"))
        row = self.audit_row(result.audit_id)
        self.assertEqual(row[0], "success")
        self.assertEqual(row[1], len("hello:README.md"))
        self.assertIsNotNone(row[2])

    def test_ticket_is_single_use_and_replay_is_blocked(self):
        ticket = self.issue()
        self.invoke(ticket)
        with self.assertRaises(ToolDeniedError):
            self.invoke(ticket)

    def test_forged_ticket_is_rejected(self):
        ticket = self.issue()
        forged = type(ticket)(
            ticket_id="not-issued", agent_id=ticket.agent_id,
            tool_id=ticket.tool_id, capability=ticket.capability,
            arguments_digest=ticket.arguments_digest, issued_at=ticket.issued_at,
            expires_at=ticket.expires_at,
        )
        with self.assertRaises(ToolDeniedError):
            self.invoke(forged)

    def test_expired_ticket_is_rejected(self):
        issued = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        ticket = self.issue(now=issued)
        with self.assertRaises(ToolDeniedError):
            self.invoke(ticket, now=issued + timedelta(seconds=61))

    def test_changed_arguments_are_rejected(self):
        ticket = self.issue()
        with self.assertRaises(ToolDeniedError):
            self.invoke(ticket, arguments={"relative_path": "secrets.txt"})

    def test_disabled_agent_and_missing_capability_are_rejected(self):
        disabled = Agent(id="engineering", name="Engineering", enabled=False,
                         mode="specialist", permissions=("project.read",))
        no_capability = Agent(id="engineering", name="Engineering", enabled=True,
                              mode="specialist", permissions=("project.write",))
        for index, agent in enumerate((disabled, no_capability)):
            gateway = ToolGateway(
                (self.spec,), {}, Path(self.temp.name) / f"denied-{index}.sqlite3",
                agents={"engineering": agent}, import_root=self.root,
            )
            with self.assertRaises(ToolDeniedError):
                gateway.issue_approval(
                    agent_id="engineering", tool_id="project.read_text",
                    arguments={"relative_path": "README.md"},
                )

    def test_permission_revocation_after_ticket_issue_blocks_invoke(self):
        ticket = self.issue()
        self.gateway._replace_agent_registry({"engineering": Agent(
            id="engineering", name="Engineering", enabled=True,
            mode="specialist", permissions=("project.write",),
        )})
        with self.assertRaises(ToolDeniedError):
            self.invoke(ticket)

    def test_gateway_public_registries_and_tool_schema_are_immutable(self):
        with self.assertRaises(TypeError):
            self.gateway.agents["attacker"] = self.agents["engineering"]
        with self.assertRaises(TypeError):
            self.gateway.specs["attacker.tool"] = self.spec
        with self.assertRaises(TypeError):
            self.gateway.handlers["project.read_text"] = HandlerRef(
                "tests.worker_handlers", "return_text"
            )
        with self.assertRaises(TypeError):
            self.spec.input_schema["extra"] = "string"

    def test_gateway_snapshots_caller_owned_registries(self):
        agents = dict(self.agents)
        refs = dict(self.refs)
        gateway = ToolGateway(
            (self.spec,), refs, Path(self.temp.name) / "snapshot.sqlite3",
            agents=agents, import_root=self.root,
        )
        agents.clear()
        refs.clear()
        ticket = gateway.issue_approval(
            agent_id="engineering", tool_id="project.read_text",
            arguments={"relative_path": "README.md"},
        )
        result = gateway.invoke(
            ticket, agent_id="engineering", arguments={"relative_path": "README.md"}
        )
        self.assertEqual(result.output, "hello:README.md")

    def test_caller_cannot_self_report_enabled_or_permissions(self):
        with self.assertRaises(TypeError):
            self.gateway.issue_approval(
                agent_id="engineering", enabled=True, permissions=("project.read",),
                tool_id="project.read_text", arguments={"relative_path": "README.md"},
            )

    def test_unknown_tool_is_rejected(self):
        with self.assertRaises(ToolDeniedError):
            self.issue(tool_id="shell.exec")

    def test_argument_schema_is_exact_and_strict(self):
        with self.assertRaises(ToolValidationError):
            self.issue(arguments={"relative_path": "README.md", "extra": True})
        with self.assertRaises(ToolValidationError):
            self.issue(arguments={"relative_path": 7})

    def test_non_read_only_tool_cannot_be_registered(self):
        with self.assertRaises(ValueError):
            ToolSpec(
                tool_id="file.delete", description="delete", capability="project.delete",
                risk="high", input_schema={},
            )

    def test_oversized_output_is_not_returned(self):
        spec = ToolSpec(
            tool_id="project.read_text", description="Read",
            capability="project.read", risk="read_only",
            input_schema={"relative_path": "string"}, max_output_chars=4,
        )
        gateway = ToolGateway(
            (spec,), {"project.read_text": HandlerRef(
                "tests.worker_handlers", "return_long_text"
            )}, Path(self.temp.name) / "oversize.sqlite3",
            agents=self.agents, import_root=self.root,
        )
        ticket = gateway.issue_approval(
            agent_id="engineering", tool_id="project.read_text",
            arguments={"relative_path": "README.md"},
        )
        result = gateway.invoke(
            ticket, agent_id="engineering", arguments={"relative_path": "README.md"}
        )
        self.assertEqual(result.status, "unknown")
        self.assertEqual(result.output, "")

    def test_audit_start_failure_blocks_worker(self):
        ticket = self.issue()
        self.audit.unlink()
        self.audit.mkdir()
        with self.assertRaises(ToolAuditError):
            self.invoke(ticket)

    def test_audit_completion_failure_leaves_started_record(self):
        ticket = self.issue()
        with closing(sqlite3.connect(self.audit)) as db:
            db.execute("""
                CREATE TRIGGER reject_audit_finish BEFORE UPDATE ON tool_audit
                BEGIN SELECT RAISE(FAIL, 'simulated audit failure'); END
            """)
        with self.assertRaises(ToolAuditError):
            self.invoke(ticket)
        with closing(sqlite3.connect(self.audit)) as db:
            row = db.execute("SELECT status, finished_at FROM tool_audit").fetchone()
        self.assertEqual(row, ("started", None))

    def test_worker_failure_is_audited_without_exception_text(self):
        gateway = ToolGateway(
            (self.spec,), {"project.read_text": HandlerRef(
                "tests.worker_handlers", "raise_runtime_error"
            )}, Path(self.temp.name) / "failure.sqlite3",
            agents=self.agents, import_root=self.root,
        )
        ticket = gateway.issue_approval(
            agent_id="engineering", tool_id="project.read_text",
            arguments={"relative_path": "README.md"},
        )
        result = gateway.invoke(
            ticket, agent_id="engineering", arguments={"relative_path": "README.md"}
        )
        self.assertEqual(result.status, "failed:RuntimeError")
        with closing(sqlite3.connect(gateway.audit_database)) as db:
            stored = db.execute("SELECT status FROM tool_audit").fetchone()[0]
        self.assertNotIn("sensitive", stored)

    def test_worker_crash_and_protocol_corruption_are_audited_unknown(self):
        marker = Path(self.temp.name) / "gateway-crash-count.txt"
        for name, function, arguments in (
            ("crash", "exit_abruptly", {"relative_path": str(marker)}),
            ("protocol", "corrupt_protocol_stdout", {"relative_path": "ignored"}),
        ):
            gateway = ToolGateway(
                (self.spec,), {"project.read_text": HandlerRef("tests.worker_handlers", function)},
                Path(self.temp.name) / f"{name}.sqlite3", agents=self.agents,
                import_root=self.root,
            )
            ticket = gateway.issue_approval(
                agent_id="engineering", tool_id="project.read_text", arguments=arguments,
            )
            result = gateway.invoke(ticket, agent_id="engineering", arguments=arguments)
            self.assertEqual(result.status, "unknown")
            self.assertEqual(result.output, "")
            with closing(sqlite3.connect(gateway.audit_database)) as db:
                row = db.execute("SELECT status, finished_at FROM tool_audit").fetchone()
            self.assertEqual(row[0], "unknown")
            self.assertIsNotNone(row[1])
        self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["invoked"])

    def test_timeout_records_unknown_outcome(self):
        spec = ToolSpec(
            tool_id="project.read_text", description="Read",
            capability="project.read", risk="read_only",
            input_schema={"relative_path": "string"}, timeout_seconds=1,
        )
        gateway = ToolGateway(
            (spec,), {"project.read_text": HandlerRef(
                "tests.worker_handlers", "too_slow"
            )}, Path(self.temp.name) / "timeout.sqlite3",
            agents=self.agents, import_root=self.root,
        )
        ticket = gateway.issue_approval(
            agent_id="engineering", tool_id="project.read_text",
            arguments={"relative_path": "README.md"},
        )
        result = gateway.invoke(
            ticket, agent_id="engineering", arguments={"relative_path": "README.md"}
        )
        self.assertEqual(result.status, "timeout_unknown")
        self.assertEqual(result.output, "")
        with closing(sqlite3.connect(gateway.audit_database)) as db:
            row = db.execute("SELECT status, finished_at FROM tool_audit").fetchone()
        self.assertEqual(row[0], "timeout_unknown")
        self.assertIsNotNone(row[1])

    def test_stale_started_audit_reconciles_to_unknown_without_retry(self):
        started = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
        ticket = self.issue(now=started)
        self.gateway.invoke(ticket, agent_id="engineering",
                            arguments={"relative_path": "README.md"}, now=started)
        with closing(sqlite3.connect(self.audit)) as db:
            db.execute(
                "UPDATE tool_audit SET status='started', finished_at=NULL"
            )
            db.commit()
        count = self.gateway.reconcile_started(
            older_than_seconds=35, now=started + timedelta(seconds=35)
        )
        self.assertEqual(count, 1)
        with closing(sqlite3.connect(self.audit)) as db:
            row = db.execute("SELECT status, finished_at FROM tool_audit").fetchone()
        self.assertEqual(row[0], "unknown")
        self.assertIsNotNone(row[1])


if __name__ == "__main__":
    unittest.main()
