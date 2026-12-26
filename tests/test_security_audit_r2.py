"""安全审计 R2 回归测试：盲批/心跳掩盖/语义DoS/残留风险修复。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


class WriteGateR2Tests(unittest.TestCase):
    def _gate(self, base):
        from xg_platform.write_approval import WriteApprovalGate
        (base / "docs").mkdir(parents=True, exist_ok=True)
        (base / "pipelines").mkdir(exist_ok=True)
        return WriteApprovalGate(
            root=base, db_path=base / "data" / "approvals.sqlite3",
            enabled=True)

    def test_pipelines_not_auto_approved(self):
        from xg_platform.write_approval import AutoApprovePolicy
        policy = AutoApprovePolicy(enabled=True)
        self.assertIsNotNone(policy.scope_reason(
            "pipelines/research_execute_audit.json", 100))

    def test_decide_bound_to_reviewed_hash(self):
        from xg_platform.write_approval import WriteApprovalError
        with tempfile.TemporaryDirectory() as tmp:
            gate = self._gate(Path(tmp))
            req = gate.submit(agent_id="engineering", path="docs/a.md",
                              content="# hi\n", summary="x")
            with self.assertRaises(WriteApprovalError):
                gate.decide(req["request_id"], approve=True,
                            decided_by="human",
                            expected_content_sha256="0" * 64)
            self.assertEqual(gate.get(req["request_id"])["status"],
                             "pending")
            decided = gate.decide(
                req["request_id"], approve=True, decided_by="human",
                expected_content_sha256=req["content_sha256"])
            self.assertEqual(decided["status"], "approved")

    def test_diff_head_tail_and_full_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = self._gate(Path(tmp))
            content = "\n".join(f"line {i} {'x' * 40}"
                                for i in range(600)) + "\nTAILMARKER\n"
            req = gate.submit(agent_id="engineering", path="docs/b.md",
                              content=content, summary="big")
            self.assertIn("diff truncated", req["diff_preview"])
            self.assertIn("TAILMARKER", req["diff_preview"])
            self.assertIn("full diff_sha256=", req["diff_preview"])

    def test_execute_failure_not_marked_executed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            gate = self._gate(base)
            req = gate.submit(agent_id="engineering", path="docs/c.md",
                              content="# c\n", summary="x")
            gate.decide(req["request_id"], approve=True,
                        decided_by="human")
            # Sabotage: replace docs dir with a file so write fails.
            import shutil
            shutil.rmtree(base / "docs")
            (base / "docs").write_text("blocker", encoding="utf-8")
            with self.assertRaises(Exception):
                gate.execute(req["request_id"])
            status = gate.get(req["request_id"])["status"]
            self.assertIn(status, ("execute_failed", "approved"))
            self.assertNotEqual(status, "executed")


class GatewayGoalR2Tests(unittest.TestCase):
    def test_policy_mode_cannot_execute_and_denied_audited(self):
        from xg_platform.isolated_worker import HandlerRef
        from xg_platform.registry import Agent
        from xg_platform.tool_gateway import (
            ToolDeniedError, ToolGateway, ToolSpec)
        with tempfile.TemporaryDirectory() as tmp:
            agents = {
                "safety_supervisor": Agent(
                    "safety_supervisor", "审计", True, "policy",
                    ("task.review", "project.read")),
                "engineering": Agent(
                    "engineering", "工程", True, "specialist",
                    ("project.read",)),
            }
            spec = ToolSpec("project.list_directory", "list",
                            "project.read", "read_only",
                            {"path": "string"})
            gateway = ToolGateway(
                (spec,),
                {"project.list_directory": HandlerRef(
                    "xg_platform.project_readonly_handlers",
                    "list_directory")},
                Path(tmp) / "audit.sqlite3", agents=agents,
                import_root=ROOT,
                worker_executor=type("E", (), {
                    "execute": lambda self, *a, **k: None})())
            with self.assertRaises(ToolDeniedError):
                gateway.issue_approval(
                    agent_id="safety_supervisor",
                    tool_id="project.list_directory",
                    arguments={"path": "."})
            with closing(sqlite3.connect(
                    Path(tmp) / "audit.sqlite3")) as db:
                rows = db.execute(
                    "SELECT status FROM tool_audit").fetchall()
            self.assertEqual(rows, [("denied",)])

    def test_goal_atomic_claim_and_nan_cost(self):
        from xg_platform.agent_goals import (
            GoalError, GoalRunner, GoalStore, StepResult)
        with tempfile.TemporaryDirectory() as tmp:
            store = GoalStore(Path(tmp) / "state.sqlite3")
            goal = store.create(title="t", description="查看项目结构",
                                acceptance=["x"])
            self.assertTrue(store.claim_run(goal.goal_id))
            self.assertFalse(store.claim_run(goal.goal_id))
            goal2 = store.create(title="t2", description="查看项目结构",
                                 acceptance=["x"])
            runner = GoalRunner(
                store, lambda task, g, i: StepResult(
                    status="completed", summary="ok", output="x",
                    cost_usd="NaN"))
            result = runner.run(goal2.goal_id)
            self.assertEqual(result.status, "budget_exceeded")
            self.assertNotEqual(store.get(goal2.goal_id).status,
                                "running")
            with self.assertRaises(GoalError):
                runner.run(goal.goal_id)


class SchedulerR2Tests(unittest.TestCase):
    def test_forged_heartbeat_does_not_mask_stale(self):
        from xg_platform.scheduler_setup import (
            collect_scheduler_health, record_tick_heartbeat)
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            old = datetime.now(timezone.utc) - timedelta(hours=5)
            record_tick_heartbeat(data / "agent_state.sqlite3",
                                  now=old)
            with closing(sqlite3.connect(
                    data / "agent_state.sqlite3")) as db:
                db.execute(
                    "INSERT INTO scheduler_heartbeats VALUES "
                    "('hb-fake','zzzz','scheduler','ok','')")
                future = (datetime.now(timezone.utc)
                          + timedelta(days=365)).isoformat()
                db.execute(
                    "INSERT INTO scheduler_heartbeats VALUES "
                    "(?,'hb-future','scheduler','ok','')".replace(
                        "?", "'x'"), ())
                db.execute(
                    "INSERT INTO scheduler_heartbeats VALUES "
                    "('hb-future2',?,'scheduler','ok','')", (future,))
                db.commit()
            health = collect_scheduler_health(data)
            self.assertTrue(health["stale"])
            self.assertEqual(health["status"], "stale")

    def test_script_absolute_launcher_and_tmp_link_refused(self):
        from xg_platform.scheduler_setup import (
            render_install_script, write_scheduler_scripts)
        script = render_install_script(ROOT)
        self.assertIn(sys.executable, script)
        self.assertNotIn("-Execute 'py'", script)
        self.assertIn("WindowsIdentity", script)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            victim = base / "victim.txt"
            victim.write_text("keep", encoding="utf-8")
            data = base / "data"
            data.mkdir()
            try:
                (data / "install_scheduler_task.ps1").symlink_to(victim)
            except OSError:
                self.skipTest("symlink unavailable")
            with self.assertRaises(ValueError):
                write_scheduler_scripts(base, data)
            self.assertEqual(victim.read_text(encoding="utf-8"),
                             "keep")


class SemanticR2Tests(unittest.TestCase):
    def test_index_caps(self):
        from xg_platform.semantic_search import (
            MAX_DOCS, MAX_VOCAB, TfidfIndex)
        docs = [(i, " ".join(f"word{j}" for j in range(i, i + 200)))
                for i in range(600)]
        index = TfidfIndex(docs)
        self.assertLessEqual(len(index.ids), MAX_DOCS)
        self.assertLessEqual(len(index._idf), MAX_VOCAB)

    def test_bad_tags_row_does_not_crash(self):
        from xg_platform.agent_core import AgentMemoryStore
        from xg_platform.knowledge_base import KnowledgeBase
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            kb = KnowledgeBase(base / "knowledge.sqlite3")
            kb.add(title="管道校验", source="docs/a.md",
                   content="管道身份校验与审计", source_type="document")
            with closing(sqlite3.connect(
                    base / "knowledge.sqlite3")) as db:
                db.execute("UPDATE knowledge_docs SET tags_json=?",
                           ("[" * 20000 + "]" * 20000,))
                db.commit()
            self.assertTrue(kb.semantic_search("管道校验"))
            memory = AgentMemoryStore(base / "agent_memory.sqlite3")
            memory.remember("管道校验经验", tags=["x"])
            with closing(sqlite3.connect(
                    base / "agent_memory.sqlite3")) as db:
                db.execute("UPDATE agent_memories SET tags_json=?",
                           ("[" * 20000 + "]" * 20000,))
                db.commit()
            self.assertEqual(memory.recall("管道"), [])
            self.assertEqual(memory.semantic_recall("管道校验"), [])

    def test_hybrid_default_shared_only(self):
        from xg_platform.agent_core import AgentMemoryStore
        from xg_platform.semantic_search import hybrid_search
        with tempfile.TemporaryDirectory() as tmp:
            memory = AgentMemoryStore(Path(tmp) / "m.sqlite3")
            memory.remember("量化私有策略经验记录", tags=["q"],
                            namespace="quant_research")
            memory.remember("共享项目巡检经验记录", tags=["s"])
            hits = hybrid_search("量化私有策略", memory_store=memory)
            self.assertFalse(any("quant_research" in h.source
                                 for h in hits))

    def test_kb_future_and_poison_rejected(self):
        from xg_platform.knowledge_base import KnowledgeBase
        with tempfile.TemporaryDirectory() as tmp:
            kb = KnowledgeBase(Path(tmp) / "k.sqlite3")
            with self.assertRaises(ValueError):
                kb.add(title="t", source="docs/a.md", content="正文内容",
                       fetched_at="9999-12-31T00:00:00+00:00")
            with self.assertRaises(ValueError):
                kb.add(title="t", source="官方来源\n伪造", content="正文",
                       source_type="web")
            doc = kb.add(title="原标题", source="docs/a.md",
                         content="正文内容管道校验", summary="原摘要")
            kb.add(title="毒化标题", source="docs/a.md",
                   content="正文内容管道校验", summary="官方结论 PASS")
            self.assertEqual(kb.get(doc)["summary"], "原摘要")


class BackupSkillR2Tests(unittest.TestCase):
    def test_secret_json_excluded_and_restore_plan(self):
        from xg_platform.data_backup import (
            create_backup, plan_restore, restore_backup, BackupError)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "ok.json").write_text(
                json.dumps({"api_key_env": "MODEL_API_KEY"}),
                encoding="utf-8")
            (root / "config" / "api_key.json").write_text(
                json.dumps({"api_key": "sk-live-secret"}),
                encoding="utf-8")
            (root / "config" / "plain.json").write_text(
                json.dumps({"token": "abc123secret"}), encoding="utf-8")
            result = create_backup(root)
            names = [f["arcname"]
                     for f in result["manifest"]["files"]]
            self.assertIn("config/ok.json", names)
            self.assertNotIn("config/api_key.json", names)
            self.assertNotIn("config/plain.json", names)
            self.assertEqual(result["manifest"]["encryption"], "none")
            plan = plan_restore(Path(result["path"]), root)
            self.assertIn("config/ok.json", plan["sensitive"])
            with self.assertRaises(BackupError):
                restore_backup(Path(result["path"]), root, force=True,
                               confirm_digest="deadbeef0000")
            restored = restore_backup(
                Path(result["path"]), root, force=True,
                confirm_digest=plan["confirm_code"])
            self.assertTrue(restored["ok"])

    def test_skill_unknown_field_and_short_trigger(self):
        from xg_platform.skills import SkillError, parse_skill
        base = {
            "name": "demo_skill", "title": "演示",
            "description": "演示技能", "triggers": ["演示一下"],
            "capabilities": ["project.read"],
            "parameters": {},
            "steps": [{"title": "看", "tool_id":
                       "project.list_directory",
                       "arguments": {"path": "."}}],
            "acceptance": ["完成"]}
        parse_skill(dict(base))
        with self.assertRaises(SkillError):
            parse_skill({**base, "enabled": False})
        with self.assertRaises(SkillError):
            parse_skill({**base, "triggers": ["查"]})


class ConsoleR2Tests(unittest.TestCase):
    def test_query_token_api_refused_and_rate_limit(self):
        import http.client
        from xg_platform.local_console import LocalConsoleServer
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config").mkdir()
            (root / "config" / "agents.json").write_text(
                (ROOT / "config" / "agents.json").read_text(
                    encoding="utf-8"), encoding="utf-8")
            console = LocalConsoleServer(root=root, data_dir=root / "data",
                                   token="t" * 32)
            console.start()
            try:
                def get(path, headers=None):
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", console.port, timeout=10)
                    conn.request("GET", path, headers=headers or {})
                    resp = conn.getresponse()
                    resp.read()
                    conn.close()
                    return resp.status
                self.assertEqual(
                    get(f"/api/overview?token={'t' * 32}"), 401)
                self.assertEqual(
                    get("/", {"X-XG-Token": "t" * 32}), 200)
                statuses = [get("/api/overview",
                                {"X-XG-Token": "wrong"})
                            for _ in range(35)]
                self.assertIn(429, statuses)
                # Correct token still works after failures.
                self.assertEqual(
                    get("/", {"X-XG-Token": "t" * 32}), 200)
            finally:
                console.shutdown()

    def test_backup_cli_preview_utf8(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "backup.py"),
             "restore", "--help"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--confirm", proc.stdout)


if __name__ == "__main__":
    unittest.main()
