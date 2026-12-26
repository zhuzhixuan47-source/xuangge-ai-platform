"""Scoped always-allow auto-approve policy tests (offline)."""
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xg_platform.write_approval import (
    AutoApprovePolicy, WriteApprovalError, WriteApprovalGate,
    load_write_policy, save_write_policy,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 25, 21, 30, tzinfo=timezone.utc)


class AutoApproveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "docs").mkdir()
        (self.root / "config").mkdir()
        (self.root / "docs" / "note.md").write_text("old\n", encoding="utf-8")
        self.db = self.root / "approvals.sqlite3"

    def gate(self, policy):
        return WriteApprovalGate(root=self.root, db_path=self.db,
                                 enabled=True, auto_approve=policy)

    def submit(self, gate, path="docs/note.md", content="new\n", now=NOW):
        return gate.submit(agent_id="engineering", path=path,
                           content=content, summary="t", now=now)

    def test_in_scope_auto_approved_and_executed_with_audit(self):
        gate = self.gate(AutoApprovePolicy(enabled=True))
        req = self.submit(gate)
        self.assertEqual(req["status"], "approved")
        self.assertEqual(req["decided_by"], "auto-approve-policy")
        result = gate.execute(req["request_id"], now=NOW)
        self.assertEqual(result["status"], "executed")
        self.assertEqual((self.root / "docs" / "note.md").read_text(
            encoding="utf-8"), "new\n")
        events = [e["event"] for e in gate.audit_trail(req["request_id"])]
        self.assertEqual(events, ["submitted", "auto_approved", "execute_started", "executed"])
        auto = gate.audit_trail(req["request_id"])[1]
        self.assertIn("content_sha256=", auto["detail"])
        self.assertIn("diff_sha256=", auto["detail"])

    def test_default_off_stays_pending(self):
        gate = self.gate(AutoApprovePolicy())
        self.assertEqual(self.submit(gate)["status"], "pending")

    def test_out_of_scope_goes_to_human(self):
        gate = self.gate(AutoApprovePolicy(enabled=True, max_bytes=16))
        big = self.submit(gate, content="x" * 100)
        self.assertEqual(big["status"], "pending")
        cfg = self.submit(gate, path="config/agents.json", content="{}\n")
        self.assertEqual(cfg["status"], "pending")
        for req in (big, cfg):
            events = [e["event"] for e in gate.audit_trail(req["request_id"])]
            self.assertEqual(events, ["submitted", "auto_approve_skipped"])
        # Human can still approve the out-of-scope request.
        gate.decide(big["request_id"], approve=True, decided_by="Cameron",
                    now=NOW)
        gate.execute(big["request_id"], now=NOW)
        self.assertEqual((self.root / "docs" / "note.md").read_text(
            encoding="utf-8"), "x" * 100)

    def test_forbidden_paths_still_refused_outright(self):
        gate = self.gate(AutoApprovePolicy(enabled=True))
        for bad in (".env", "secrets/key.txt", "../escape.md",
                    "docs/.hidden.md"):
            with self.assertRaises(WriteApprovalError):
                self.submit(gate, path=bad)

    def test_rate_limit_falls_back_to_human(self):
        gate = self.gate(AutoApprovePolicy(
            enabled=True, rate_limit=2, rate_window_seconds=3600))
        self.assertEqual(self.submit(gate, path="docs/a.md")["status"],
                         "approved")
        self.assertEqual(self.submit(gate, path="docs/b.md")["status"],
                         "approved")
        third = self.submit(gate, path="docs/c.md")
        self.assertEqual(third["status"], "pending")
        detail = gate.audit_trail(third["request_id"])[-1]["detail"]
        self.assertIn("rate limit", detail)
        # After the window passes, auto-approve resumes.
        later = NOW + timedelta(seconds=3601)
        self.assertEqual(
            self.submit(gate, path="docs/d.md", now=later)["status"],
            "approved")

    def test_toggle_off_returns_to_human(self):
        gate = self.gate(AutoApprovePolicy(enabled=True))
        gate.set_auto_approve(False)
        self.assertEqual(self.submit(gate)["status"], "pending")
        self.assertFalse(gate.policy_status()["enabled"])

    def test_config_roundtrip_and_missing_is_off(self):
        config = self.root / "config" / "write_policy.json"
        self.assertFalse(load_write_policy(config).enabled)
        save_write_policy(config, AutoApprovePolicy(enabled=True,
                                                    rate_limit=5))
        loaded = load_write_policy(config)
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.rate_limit, 5)
        gate = WriteApprovalGate.from_config(
            root=self.root, db_path=self.db, config_path=config)
        self.assertEqual(self.submit(gate)["status"], "approved")
        config.write_text("{broken", encoding="utf-8")
        with self.assertRaises(WriteApprovalError):
            load_write_policy(config)

    def test_repo_config_enables_scoped_policy(self):
        policy = load_write_policy(ROOT / "config" / "write_policy.json")
        self.assertTrue(policy.enabled)
        self.assertLessEqual(policy.max_bytes, 256 * 1024)
        self.assertIn("config/", policy.denied_prefixes)

    def test_cli_policy_toggle_and_audit(self):
        config = self.root / "config" / "write_policy.json"
        save_write_policy(config, AutoApprovePolicy(enabled=True))
        gate = WriteApprovalGate.from_config(
            root=self.root, db_path=self.db, config_path=config)
        req = self.submit(gate)
        base = [sys.executable, str(ROOT / "tools" / "approvals.py"),
                "--db", str(self.db), "--config", str(config)]
        audit = subprocess.run(base + ["audit", req["request_id"]],
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               timeout=60)
        self.assertEqual(audit.returncode, 0, audit.stderr)
        self.assertIn("auto_approved", audit.stdout)
        off = subprocess.run(base + ["policy", "off"], capture_output=True,
                             text=True, encoding="utf-8", errors="replace",
                             timeout=60)
        self.assertEqual(off.returncode, 0, off.stderr)
        self.assertFalse(load_write_policy(config).enabled)


if __name__ == "__main__":
    unittest.main()
