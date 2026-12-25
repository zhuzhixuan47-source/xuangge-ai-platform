"""可观测性测试：健康检查 / 审计哈希链 / 告警中心。"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_core import CoordinationAudit  # noqa: E402
from xg_platform.observability import (  # noqa: E402
    AlertStore, collect_alerts, collect_health, verify_audit_chains)
from xg_platform.write_approval import WriteApprovalGate  # noqa: E402


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.data.mkdir(parents=True)
        (self.root / "config").mkdir()
        (self.root / "config" / "agents.json").write_text(
            (ROOT / "config" / "agents.json").read_text(
                encoding="utf-8"), encoding="utf-8")

    def _seed_coordination(self, count=3):
        audit = CoordinationAudit(self.data / "coordination_audit.sqlite3")
        for i in range(count):
            audit.record(f"event_{i}", from_role="general_manager",
                         to_role="auditor", envelope_id=f"env-{i}",
                         detail=f"detail {i}")
        return audit

    def test_audit_chain_valid_and_tamper_detected(self):
        self._seed_coordination()
        chains = {c["table"]: c for c in verify_audit_chains(self.data)}
        self.assertTrue(chains["coordination_audit"]["ok"])
        self.assertEqual(chains["coordination_audit"]["rows"], 3)
        # 篡改中间行 detail
        with closing(sqlite3.connect(
                self.data / "coordination_audit.sqlite3")) as db:
            db.execute("UPDATE coordination_audit SET detail='forged' "
                       "WHERE chain_seq=2")
            db.commit()
        chains = {c["table"]: c for c in verify_audit_chains(self.data)}
        self.assertFalse(chains["coordination_audit"]["ok"])
        self.assertTrue(any("篡改" in i or "不匹配" in i
                            for i in chains["coordination_audit"]
                            ["issues"]))

    def test_audit_chain_deletion_detected(self):
        self._seed_coordination()
        with closing(sqlite3.connect(
                self.data / "coordination_audit.sqlite3")) as db:
            db.execute("DELETE FROM coordination_audit WHERE chain_seq=2")
            db.commit()
        chains = {c["table"]: c for c in verify_audit_chains(self.data)}
        self.assertFalse(chains["coordination_audit"]["ok"])

    def test_legacy_rows_backfilled(self):
        path = self.data / "coordination_audit.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE coordination_audit ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,"
                "event TEXT NOT NULL, from_role TEXT, to_role TEXT,"
                "envelope_id TEXT, detail TEXT NOT NULL)")
            db.execute(
                "INSERT INTO coordination_audit VALUES "
                "(1,'2026-12-25T00:00:00+00:00','old','a','b','e','d')")
            db.commit()
        audit = CoordinationAudit(path)  # ensure 时回填
        audit.record("new", detail="x")
        chains = {c["table"]: c for c in verify_audit_chains(self.data)}
        self.assertTrue(chains["coordination_audit"]["ok"])
        self.assertEqual(chains["coordination_audit"]["rows"], 2)

    def test_write_audit_chain(self):
        gate = WriteApprovalGate(
            root=self.root, db_path=self.data / "approvals.sqlite3",
            enabled=True)
        request = gate.submit(agent_id="engineering", path="note.md",
                              content="hello\n", summary="test")
        gate.decide(request["request_id"], approve=True,
                    decided_by="cameron")
        chains = {c["table"]: c for c in verify_audit_chains(self.data)}
        self.assertTrue(chains["write_audit"]["ok"], chains)
        self.assertGreaterEqual(chains["write_audit"]["rows"], 2)

    def test_health_score_and_issues(self):
        self._seed_coordination(1)
        health = collect_health(self.root, self.data)
        self.assertGreaterEqual(health["score"], 60)
        names = [c["name"] for c in health["checks"]]
        self.assertIn("磁盘空间", names)
        self.assertIn("配置有效性", names)
        self.assertTrue(any("审计链" in n for n in names))
        # 损坏配置 -> fail + 扣分
        (self.root / "config" / "agents.json").write_text(
            "{broken", encoding="utf-8")
        bad = collect_health(self.root, self.data)
        self.assertLess(bad["score"], health["score"])
        self.assertTrue(any(c["name"] == "配置有效性"
                            and c["status"] == "fail"
                            for c in bad["issues"]))

    def test_health_raise_alerts_dedupes(self):
        (self.root / "config" / "agents.json").write_text(
            "{broken", encoding="utf-8")
        collect_health(self.root, self.data, raise_alerts=True)
        collect_health(self.root, self.data, raise_alerts=True)
        data = collect_alerts(self.data)
        health_alerts = [a for a in data["alerts"]
                         if a["source"] == "health"
                         and "配置有效性" in a["message"]]
        self.assertEqual(len(health_alerts), 1)
        self.assertEqual(health_alerts[0]["occurrences"], 2)

    def test_alert_lifecycle_and_ack(self):
        store = AlertStore(self.data / "agent_state.sqlite3")
        first = store.raise_alert(
            source="goals", severity="critical",
            category="budget_exceeded", message="目标预算超限",
            dedupe_key="goal:g1:budget_exceeded")
        again = store.raise_alert(
            source="goals", severity="critical",
            category="budget_exceeded", message="目标预算超限",
            dedupe_key="goal:g1:budget_exceeded")
        self.assertEqual(first["alert_id"], again["alert_id"])
        self.assertEqual(again["occurrences"], 2)
        self.assertEqual(store.unacknowledged_count(), 1)
        self.assertTrue(store.acknowledge(first["alert_id"]))
        self.assertFalse(store.acknowledge(first["alert_id"]))
        self.assertEqual(store.unacknowledged_count(), 0)
        # 确认后同 key 可再报为新告警
        third = store.raise_alert(
            source="goals", severity="critical",
            category="budget_exceeded", message="目标预算超限",
            dedupe_key="goal:g1:budget_exceeded")
        self.assertNotEqual(third["alert_id"], first["alert_id"])
        with self.assertRaises(ValueError):
            store.raise_alert(source="x", severity="fatal",
                              category="c", message="m")

    def test_goal_budget_exceeded_raises_alert(self):
        from xg_platform.agent_goals import (
            GoalRunner, GoalStore, StepResult)
        store = GoalStore(self.data / "agent_state.sqlite3")
        goal = store.create(title="巡检", description="查看结构；查看系统",
                            acceptance=["ok"], max_steps=1,
                            max_cost_usd="0.10")
        runner = GoalRunner(
            store,
            executor=lambda task, g, i: StepResult(
                status="completed", summary="ok", output="ok",
                audit_id="a1"))
        result = runner.run(goal.goal_id)
        self.assertEqual(result.status, "budget_exceeded")
        data = collect_alerts(self.data)
        self.assertTrue(any(a["source"] == "goals"
                            and a["category"] == "budget_exceeded"
                            for a in data["alerts"]))

    def test_chat_alerts_and_health_commands(self):
        from xg_platform.agent_chat import build_chat_service
        service = build_chat_service(
            root=ROOT, data_dir=self.data,
            registry_path=ROOT / "config" / "agents.json")
        store = AlertStore(self.data / "agent_state.sqlite3")
        alert = store.raise_alert(
            source="health", severity="warning", category="health_check",
            message="测试告警", dedupe_key="test:1")
        text = service.handle_command("/alerts")
        self.assertIn("告警中心", text)
        self.assertIn(alert["alert_id"], text)
        ack = service.handle_command(f"/alerts ack {alert['alert_id']}")
        self.assertIn("已确认", ack)
        health = service.handle_command("/health")
        self.assertIn("健康分", health)

    def test_health_cli(self):
        self._seed_coordination(2)
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "health.py"),
             "--data-dir", str(self.data), "--json"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        payload = json.loads(proc.stdout)
        self.assertIn("score", payload)
        self.assertIn("checks", payload)
        chains = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "health.py"),
             "--data-dir", str(self.data), "verify-chains"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        self.assertEqual(chains.returncode, 0, chains.stdout)
        self.assertIn("coordination_audit", chains.stdout)
        store = AlertStore(self.data / "agent_state.sqlite3")
        alert = store.raise_alert(
            source="test", severity="info", category="c",
            message="cli 告警", dedupe_key="cli:1")
        ack = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "health.py"),
             "--data-dir", str(self.data), "ack", alert["alert_id"]],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=120)
        self.assertEqual(ack.returncode, 0, ack.stdout + ack.stderr)
        self.assertIn("已确认", ack.stdout)

    def test_dashboard_health_section(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "dashboard", ROOT / "tools" / "dashboard.py")
        dashboard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(dashboard)
        self._seed_coordination(1)
        store = AlertStore(self.data / "agent_state.sqlite3")
        store.raise_alert(source="health", severity="warning",
                          category="health_check", message="仪表盘告警",
                          dedupe_key="dash:1")
        page = dashboard.render_html(
            dashboard.collect_dashboard(self.data))
        self.assertIn("健康与告警", page)
        self.assertIn("健康分", page)
        self.assertIn("仪表盘告警", page)
        self.assertIn("审计链 coordination_audit", page)


if __name__ == "__main__":
    unittest.main()
