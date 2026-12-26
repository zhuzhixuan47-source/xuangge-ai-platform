"""v0.5 第一轮测试：目标终身预算 / 技能门 / 联邦审计链。

R3 残余收尾：终身预算跨运行累计、超限拒绝；高风险技能
默认关、显式开启；联邦委托/共享决策哈希链留痕可验。
全离线、零成本，不启动 Listener/SCM，不发真实请求。
"""
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_goals import (  # noqa: E402
    GoalError, GoalRunner, GoalStore, StepResult,
    default_lifetime_budget)
from xg_platform.federation import (  # noqa: E402
    FederationAuditLog, FederationError, MemorySharePolicy,
    TrustRegistry, build_delegation_envelope, create_identity,
    evaluate_delegation)
from xg_platform.observability import verify_audit_chains  # noqa: E402
from xg_platform.skills import (  # noqa: E402
    collect_skill_rows, enabled_skills, load_catalog, load_skills,
    set_skill_enabled, skill_enabled, load_skill_state)

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _run_cli(script, *args):
    return subprocess.run(
        [sys.executable, str(ROOT / "tools" / script), *args],
        capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=120)


class LifetimeBudgetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name) / "data"
        self.store = GoalStore(self.data / "agent_state.sqlite3")

    def _goal(self, **kwargs):
        defaults = dict(
            title="终身预算目标",
            description="查看项目结构；查看系统信息",
            acceptance=["标记"], max_steps=10, max_cost_usd="0.10")
        defaults.update(kwargs)
        return self.store.create(**defaults)

    def test_default_and_explicit_lifetime_budget(self):
        goal = self._goal()
        # 默认 = 单次预算 10 倍
        self.assertEqual(goal.lifetime_max_steps, 100)
        self.assertEqual(goal.lifetime_max_cost_usd, "1.00")
        self.assertEqual(default_lifetime_budget(50, "5"),
                         (500, default_lifetime_budget(50, "5")[1]))
        explicit = self._goal(lifetime_max_steps=3,
                              lifetime_max_cost_usd="0.25")
        self.assertEqual(explicit.lifetime_max_steps, 3)
        self.assertEqual(
            self.store.get(explicit.goal_id).lifetime_max_cost_usd,
            "0.25")
        for kwargs in ({"lifetime_max_steps": 0},
                       {"lifetime_max_steps": 501},
                       {"lifetime_max_steps": True},
                       {"lifetime_max_cost_usd": "0"},
                       {"lifetime_max_cost_usd": "50.01"},
                       {"lifetime_max_cost_usd": "nan"},
                       {"lifetime_max_cost_usd": "inf"}):
            with self.assertRaises(GoalError, msg=str(kwargs)):
                self._goal(**kwargs)

    def test_cumulative_steps_across_runs_and_refusal(self):
        goal = self._goal(lifetime_max_steps=3)
        calls = []

        def executor(task, _goal, index):
            calls.append(task)
            return StepResult(status="completed", output="普通产出",
                              audit_id="a")

        runner = GoalRunner(self.store, executor)
        first = runner.run(goal.goal_id)
        self.assertEqual(first.status, "acceptance_failed")
        self.assertEqual(first.lifetime_steps_used, 2)
        # 第二次运行：累计只剩 1 步，第二步执行前被终身预算拦下
        second = runner.run(goal.goal_id)
        self.assertEqual(second.status, "budget_exceeded")
        self.assertIn("fail:lifetime_budget_steps", second.decisions)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.store.cumulative_steps(goal.goal_id), 3)
        usage = self.store.lifetime_usage(goal.goal_id)
        self.assertTrue(usage["exhausted"])
        self.assertEqual(usage["lifetime_steps_remaining"], 0)
        # 耗尽后拒绝再跑：零新执行
        third = runner.run(goal.goal_id)
        self.assertEqual(third.status, "budget_exceeded")
        self.assertIn("fail:lifetime_budget_exhausted",
                      third.decisions)
        self.assertEqual(len(calls), 3)
        # 调单次预算不自动放大终身预算；显式调高终身后可继续
        self.store.update(goal.goal_id, max_steps=50)
        self.assertEqual(
            self.store.get(goal.goal_id).lifetime_max_steps, 3)
        self.store.update(goal.goal_id, lifetime_max_steps=10)

        def good_executor(task, _goal, index):
            calls.append(task)
            return StepResult(status="completed", output="标记产出",
                              audit_id="a")

        fourth = GoalRunner(self.store, good_executor).run(goal.goal_id)
        self.assertEqual(fourth.status, "completed")
        self.assertEqual(fourth.lifetime_steps_used, 5)

    def test_cumulative_cost_across_runs(self):
        goal = self._goal(max_cost_usd="1",
                          lifetime_max_cost_usd="0.0012")
        calls = []

        def executor(task, _goal, index):
            calls.append(task)
            return StepResult(status="completed", output="标记",
                              audit_id="a", cost_usd="0.001")

        result = GoalRunner(self.store, executor).run(goal.goal_id)
        self.assertEqual(result.status, "budget_exceeded")
        self.assertIn("fail:lifetime_budget_cost", result.decisions)
        self.assertEqual(len(calls), 1)  # 第二步执行前拦下
        self.assertEqual(
            self.store.cumulative_cost_usd(goal.goal_id), "0.001")
        # 显式调高终身成本后可跑完
        self.store.update(goal.goal_id, lifetime_max_cost_usd="1")
        result2 = GoalRunner(self.store, executor).run(goal.goal_id)
        self.assertEqual(result2.status, "completed")
        self.assertEqual(result2.lifetime_cost_used_usd, "0.003")

    def test_legacy_db_migration_backfills_lifetime(self):
        legacy = Path(self._tmp.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy)) as db:
            db.executescript("""
                CREATE TABLE agent_goals (
                    goal_id TEXT PRIMARY KEY, title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    acceptance_json TEXT NOT NULL,
                    max_steps INTEGER NOT NULL,
                    max_cost_usd TEXT NOT NULL,
                    status TEXT NOT NULL, steps_used INTEGER NOT NULL,
                    cost_used_usd TEXT NOT NULL, verdict TEXT,
                    summary TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL);
                INSERT INTO agent_goals VALUES (
                    'goal-legacy', '旧目标', '查看结构', '["src"]',
                    10, '0.10', 'pending', 0, '0', NULL, '',
                    '2026-12-25T00:00:00+00:00',
                    '2026-12-25T00:00:00+00:00');
            """)
            db.commit()
        store = GoalStore(legacy)
        goal = store.get("goal-legacy")
        self.assertEqual(goal.lifetime_max_steps, 100)
        self.assertEqual(goal.lifetime_max_cost_usd, "1.00")

    def test_cli_create_status_lifetime(self):
        proc = _run_cli(
            "goals.py", "--data-dir", str(self.data), "create",
            "--title", "终身目标", "--description", "查看项目结构",
            "--accept", "src", "--lifetime-max-steps", "7",
            "--lifetime-max-cost", "0.5", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["lifetime_max_steps"], 7)
        proc = _run_cli(
            "goals.py", "--data-dir", str(self.data), "status",
            payload["goal_id"], "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        usage = json.loads(proc.stdout)["lifetime_usage"]
        self.assertEqual(usage["lifetime_max_steps"], 7)
        self.assertFalse(usage["exhausted"])
        proc = _run_cli(
            "goals.py", "--data-dir", str(self.data), "create",
            "--title", "x", "--description", "y", "--accept", "z",
            "--lifetime-max-steps", "9999")
        self.assertEqual(proc.returncode, 2)


class SkillGateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.skills_dir = base / "skills"
        shutil.copytree(ROOT / "skills", self.skills_dir)
        self.data_dir = base / "data"

    def test_risk_levels_derived_from_steps(self):
        skills = load_skills()
        self.assertEqual(skills["project_inspection"].risk_level,
                         "standard")
        self.assertTrue(skills["project_inspection"].default_enabled)
        for name in ("code_review", "config_audit",
                     "data_quality_check", "dependency_health_check",
                     "document_summary", "log_troubleshooting",
                     "weekly_report"):
            self.assertEqual(skills[name].risk_level, "elevated", name)
            self.assertFalse(skills[name].default_enabled, name)
        entries = {e.name: e for e in load_catalog()}
        self.assertEqual(entries["weekly_report"].risk_level,
                         "elevated")
        self.assertEqual(entries["project_inspection"].risk_level,
                         "standard")

    def test_elevated_default_off_explicit_enable(self):
        enabled = enabled_skills(self.skills_dir,
                                 data_dir=self.data_dir)
        self.assertEqual(set(enabled), {"project_inspection"})
        rows = collect_skill_rows(self.skills_dir,
                                  data_dir=self.data_dir)
        self.assertEqual(rows["enabled_count"], 1)
        weekly = [r for r in rows["skills"]
                  if r["name"] == "weekly_report"][0]
        self.assertFalse(weekly["enabled"])
        self.assertEqual(weekly["risk_level"], "elevated")
        self.assertFalse(weekly["default_enabled"])
        # 显式启用后可用；显式禁用优先
        set_skill_enabled("weekly_report", True,
                          skills_dir=self.skills_dir,
                          data_dir=self.data_dir)
        self.assertIn("weekly_report", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))
        set_skill_enabled("project_inspection", False,
                          skills_dir=self.skills_dir,
                          data_dir=self.data_dir)
        self.assertNotIn("project_inspection", enabled_skills(
            self.skills_dir, data_dir=self.data_dir))
        state = load_skill_state(self.data_dir)
        skill = load_skills(self.skills_dir)["code_review"]
        self.assertFalse(skill_enabled("code_review", state, skill))

    def test_cli_list_run_blocked_then_enable(self):
        base = ["--skills-dir", str(self.skills_dir),
                "--data-dir", str(self.data_dir)]
        proc = _run_cli("skills.py", *base, "list")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("高风险", proc.stdout)
        proc = _run_cli("skills.py", *base, "run", "document_summary")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("高风险技能默认禁用", proc.stdout)
        proc = _run_cli("skills.py", *base, "enable",
                        "document_summary")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = _run_cli("skills.py", *base, "show", "document_summary")
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["enabled"])
        self.assertEqual(payload["risk_level"], "elevated")


class FederationAuditChainTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name) / "data"
        self.log = FederationAuditLog.for_data_dir(self.data)
        self.local = create_identity(
            "本机", secret=hashlib.sha256(b"local").digest(), now=NOW)
        self.peer = create_identity(
            "对端", secret=hashlib.sha256(b"peer").digest(), now=NOW)

    def test_record_verify_and_decision_helpers(self):
        envelope = build_delegation_envelope(
            self.peer, to_instance=self.local.instance_id,
            task="巡检项目", acceptance_criteria=["src"],
            capability="project.read", now=NOW)
        verdict = evaluate_delegation(
            envelope, local_instance_id=self.local.instance_id,
            trust=TrustRegistry(), now=NOW)
        self.assertEqual(verdict["decision"], "rejected")
        row = self.log.record_delegation_evaluation(envelope, verdict)
        self.assertEqual(row["decision"], "rejected")
        self.assertEqual(row["peer_instance"], self.peer.instance_id)
        self.assertNotIn("巡检项目", row["detail_preview"])
        share = MemorySharePolicy().evaluate(
            self.peer.instance_id, "shared", now=NOW)
        self.log.record_share_evaluation(
            self.peer.instance_id, "shared", share)
        result = self.log.verify()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["rows"], 2)
        rows = self.log.list(10)
        self.assertEqual([r["chain_seq"] for r in rows], [2, 1])
        # observability 统一校验包含联邦链
        chains = {c["table"]: c
                  for c in verify_audit_chains(self.data)}
        self.assertIn("federation_audit", chains)
        self.assertTrue(chains["federation_audit"]["ok"])

    def test_tamper_and_delete_detected(self):
        self.log.record("share_evaluated", decision="denied",
                        peer_instance=self.peer.instance_id,
                        detail="namespace=shared")
        self.log.record("delegation_built", decision="recorded",
                        peer_instance=self.peer.instance_id,
                        detail="delegation=dlg-x")
        with closing(sqlite3.connect(self.log.db_path)) as db:
            db.execute("UPDATE federation_audit SET decision='allowed' "
                       "WHERE chain_seq=1")
            db.commit()
        self.assertFalse(self.log.verify()["ok"])
        with closing(sqlite3.connect(self.log.db_path)) as db:
            db.execute("UPDATE federation_audit SET decision='denied' "
                       "WHERE chain_seq=1")
            db.execute("DELETE FROM federation_audit WHERE chain_seq=1")
            db.commit()
        result = self.log.verify()
        self.assertFalse(result["ok"])
        self.assertTrue(result["issues"])

    def test_secret_detail_redacted_and_validation(self):
        row = self.log.record(
            "share_evaluated", decision="denied",
            detail="namespace=shared password=hunter2secretvalue")
        self.assertEqual(row["detail_preview"], "[疑似密钥已脱敏]")
        self.assertNotIn(b"hunter2secretvalue",
                         self.log.db_path.read_bytes())
        for kwargs in ({"event": "nope", "decision": "denied"},
                       {"event": "share_evaluated",
                        "decision": "acceptable"},
                       {"event": "share_evaluated",
                        "decision": "denied",
                        "peer_instance": "not-an-instance"}):
            event = kwargs.pop("event")
            with self.assertRaises(FederationError, msg=str(kwargs)):
                self.log.record(event, **kwargs)

    def test_cli_share_check_audit_list_verify(self):
        base = ["--data-dir", str(self.data)]
        proc = _run_cli("federation.py", *base, "share-check",
                        "--to", self.peer.instance_id)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("拒绝", proc.stdout)
        proc = _run_cli("federation.py", *base, "audit-list")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("share_evaluated", proc.stdout)
        self.assertIn("denied", proc.stdout)
        proc = _run_cli("federation.py", *base, "audit-verify",
                        "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["rows"], 1)
        proc = _run_cli("federation.py", *base, "status", "--json")
        status = json.loads(proc.stdout)
        self.assertEqual(status["audit_chain"], "federation_audit")
        self.assertEqual(status["audit_chain_status"]["rows"], 1)


if __name__ == "__main__":
    unittest.main()
