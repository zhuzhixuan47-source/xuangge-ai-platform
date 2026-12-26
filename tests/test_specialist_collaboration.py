"""多智能体真协作测试：专长路由 / 流水线 / 角色记忆隔离。"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from xg_platform.agent_core import (
    AgentMemoryStore, CompositeAgentService, CoordinationAudit,
    MultiAgentCoordinator,
)
from xg_platform.agent_runtime import AgentRuntime
from xg_platform.readonly_agent_loop import (
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway,
)
from xg_platform.specialist_collaboration import (
    CollaborationError, CollaborationPipeline, SpecialistRouter,
    load_pipeline_template, parse_pipeline_template,
)

ROOT = Path(__file__).resolve().parents[1]


def write_registry(path: Path, *, quant_enabled: bool = False):
    path.write_text(json.dumps({"schema_version": 1, "agents": [
        {"id": "commander", "name": "总经理", "enabled": True,
         "mode": "orchestrator",
         "permissions": ["task.route", "task.summarize",
                         "memory.read", "memory.write"]},
        {"id": "global_intelligence", "name": "全球情报",
         "enabled": False, "mode": "specialist",
         "permissions": ["research.public", "web.read"]},
        {"id": "quant_research", "name": "量化研究",
         "enabled": quant_enabled, "mode": "specialist",
         "permissions": ["research.quant", "backtest.offline",
                         "okx.readonly", "paper.trade"]},
        {"id": "engineering", "name": "研发工程", "enabled": True,
         "mode": "specialist", "permissions": ["project.read"]},
        {"id": "computer_automation", "name": "电脑自动化",
         "enabled": False, "mode": "specialist",
         "permissions": ["computer.read",
                         "computer.write.approved"]},
        {"id": "business_operations", "name": "商业运营",
         "enabled": False, "mode": "specialist",
         "permissions": ["business.research", "content.draft"]},
        {"id": "safety_supervisor", "name": "审计员", "enabled": True,
         "mode": "policy",
         "permissions": ["task.review", "memory.read"]},
    ]}), encoding="utf-8")


class SpecialistCollaborationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.td = Path(self.temp.name)
        self.registry = self.td / "agents.json"
        write_registry(self.registry)
        self.runtime = AgentRuntime(self.registry)
        self.memory = AgentMemoryStore(self.td / "memory.sqlite3")
        self.coordinator = MultiAgentCoordinator(
            self.runtime,
            CoordinationAudit(self.td / "coord.sqlite3"))
        gateway = create_offline_readonly_tool_gateway(
            audit_database=self.td / "tool_audit.sqlite3",
            agents=self.runtime.agents)
        self.loop = ReadOnlyAgentLoop(
            agent_runtime=self.runtime, tool_gateway=gateway)
        self.composite = CompositeAgentService(
            runtime=self.runtime, readonly_loop=self.loop,
            memory=self.memory, coordinator=self.coordinator)
        self.router = SpecialistRouter(self.runtime)
        self.pipeline = CollaborationPipeline(
            runtime=self.runtime, composite=self.composite,
            memory=self.memory, coordinator=self.coordinator)

    # ------------------------------------------------------ 专长路由
    def test_domain_dispatch_to_specialists(self):
        cases = [
            ("查看项目结构和代码", "engineering", "execute"),
            ("分析 BTC 行情与回测", "quant_research", "plan_only"),
            ("汇总全球动态新闻情报", "global_intelligence",
             "plan_only"),
            ("帮我写营销文案做推广", "business_operations",
             "plan_only"),
            ("点击桌面打开应用", "computer_automation", "plan_only"),
            ("随便聊聊", "commander", "plan_only"),
        ]
        for goal, agent_id, mode in cases:
            with self.subTest(goal=goal):
                assignment = self.router.route(goal)
                self.assertEqual(assignment.agent_id, agent_id)
                self.assertEqual(assignment.mode, mode)
        explicit = self.router.route("随便聊聊", domain="quant")
        self.assertEqual(explicit.agent_id, "quant_research")
        with self.assertRaises(CollaborationError):
            self.router.route("x", domain="nope")
        with self.assertRaises(CollaborationError):
            self.router.route("  ")

    def test_capability_validation_never_reroutes(self):
        # 量化角色没有 project.read：明确索要该能力直接 blocked，
        # 绝不改派 engineering 绕过。
        assignment = self.router.route(
            "分析 BTC 行情", capability="project.read")
        self.assertEqual(assignment.mode, "blocked")
        self.assertEqual(assignment.agent_id, "quant_research")
        # 写/交易能力任何角色都不因路由获得。
        assignment = self.router.route(
            "查看项目结构", capability="project.write")
        self.assertEqual(assignment.mode, "blocked")

    def test_roster_shows_roles_and_namespaces(self):
        rows = {r["agent_id"]: r for r in self.router.roster()}
        self.assertFalse(rows["quant_research"]["enabled"])
        self.assertTrue(rows["engineering"]["enabled"])
        self.assertEqual(rows["engineering"]["memory_namespace"],
                         "engineering")
        self.assertEqual(rows["safety_supervisor"]["mode"], "policy")

    # ------------------------------------------------------ 流水线
    def test_pipeline_end_to_end_engineering(self):
        self.memory.remember(
            "项目结构巡检经验：先看 src 目录",
            namespace="engineering", importance=0.9)
        result = self.pipeline.run(
            task_id="pipe-1", goal="查看项目结构",
            tool_id="project.list_directory",
            arguments={"path": ""})
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.verdict, "PASS")
        self.assertEqual(
            [s.name for s in result.stages],
            ["research", "execute", "audit"])
        self.assertEqual(
            [s.status for s in result.stages],
            ["completed", "completed", "completed"])
        self.assertEqual(result.stages[2].agent_id,
                         "safety_supervisor")
        self.assertTrue(result.audit_id)
        # 段间传递：执行段输入含研究产出，审计段输入含执行审计。
        self.assertIn("研究产出", result.stages[1].input_summary)
        self.assertIn(result.audit_id,
                      result.stages[2].input_summary)
        # 经验沉淀进 engineering 区，不进共享区。
        self.assertGreaterEqual(self.memory.count("engineering"), 2)
        self.assertEqual(self.memory.count("shared"), 0)
        self.assertTrue(result.recalled_memory_ids)

    def test_pipeline_disabled_specialist_plan_only(self):
        result = self.pipeline.run(
            task_id="pipe-2", goal="分析 BTC 行情并回测策略",
            tool_id="project.list_directory",
            arguments={"path": ""})
        self.assertEqual(result.status, "planned_only")
        self.assertEqual(result.assignment.agent_id, "quant_research")
        self.assertEqual(result.stages[0].status, "planned_only")
        self.assertEqual(result.stages[1].status, "skipped")
        self.assertEqual(result.stages[2].status, "skipped")
        self.assertIsNone(result.audit_id)
        self.assertIn("未执行", result.output)
        # 未执行不沉淀任何记忆。
        self.assertEqual(self.memory.count(), 0)

    def test_pipeline_enabled_without_read_capability_blocked(self):
        # 即使量化角色被启用，没有 project.read 也不能执行只读
        # 工具（能力校验不变，不换角色绕过）。
        write_registry(self.registry, quant_enabled=True)
        runtime = AgentRuntime(self.registry)
        coordinator = MultiAgentCoordinator(
            runtime, CoordinationAudit(self.td / "coord2.sqlite3"))
        gateway = create_offline_readonly_tool_gateway(
            audit_database=self.td / "tool_audit2.sqlite3",
            agents=runtime.agents)
        composite = CompositeAgentService(
            runtime=runtime,
            readonly_loop=ReadOnlyAgentLoop(
                agent_runtime=runtime, tool_gateway=gateway),
            memory=self.memory, coordinator=coordinator)
        pipeline = CollaborationPipeline(
            runtime=runtime, composite=composite,
            memory=self.memory, coordinator=coordinator)
        result = pipeline.run(
            task_id="pipe-3", goal="分析 BTC 行情",
            tool_id="project.list_directory",
            arguments={"path": ""})
        self.assertEqual(result.status, "blocked")
        self.assertEqual(result.stages[0].status, "completed")
        self.assertEqual(result.stages[1].status, "failed")
        self.assertEqual(result.stages[2].status, "skipped")

    def test_pipeline_audit_marker_missing_fails(self):
        result = self.pipeline.run(
            task_id="pipe-4", goal="查看项目结构",
            tool_id="project.list_directory",
            arguments={"path": ""},
            acceptance_markers=("不存在的验收标记XYZ",))
        self.assertEqual(result.status, "audit_failed")
        self.assertEqual(result.verdict, "FAIL")
        self.assertEqual(result.stages[2].status, "failed")

    def test_pipeline_template_validation(self):
        template = load_pipeline_template()
        self.assertEqual(
            [s.name for s in template.stages],
            ["research", "execute", "audit"])
        data = template.to_dict()
        bad = json.loads(json.dumps(data))
        bad["stages"][2]["role"] = "specialist"
        with self.assertRaises(CollaborationError):
            parse_pipeline_template(bad)
        bad = json.loads(json.dumps(data))
        bad["stages"] = list(reversed(bad["stages"]))
        with self.assertRaises(CollaborationError):
            parse_pipeline_template(bad)
        bad = json.loads(json.dumps(data))
        bad["extra"] = 1
        with self.assertRaises(CollaborationError):
            parse_pipeline_template(bad)

    # ------------------------------------------------------ 记忆隔离
    def test_role_memory_isolation_and_shared(self):
        self.memory.remember("工程私有经验 Guardian 巡检",
                             namespace="engineering")
        self.memory.remember("量化私有经验 Guardian 回测",
                             namespace="quant_research")
        self.memory.remember("共享经验 Guardian 安全门",
                             namespace="shared")
        engineering = self.memory.recall(
            "Guardian", namespace="engineering")
        contents = [r.content for r in engineering]
        self.assertTrue(any("工程私有" in c for c in contents))
        self.assertTrue(any("共享经验" in c for c in contents))
        self.assertFalse(any("量化私有" in c for c in contents))
        quant_only = self.memory.recall(
            "Guardian", namespace="quant_research",
            include_shared=False)
        self.assertEqual(len(quant_only), 1)
        self.assertEqual(quant_only[0].namespace, "quant_research")
        # 旧口径（不指定命名空间）仍召回全部，向后兼容。
        self.assertEqual(len(self.memory.recall("Guardian")), 3)
        counts = self.memory.namespace_counts()
        self.assertEqual(counts, {"engineering": 1,
                                  "quant_research": 1, "shared": 1})
        with self.assertRaises(ValueError):
            self.memory.remember("x", namespace="Bad Namespace!")
        with self.assertRaises(ValueError):
            self.memory.recall("x", namespace="../etc")

    def test_memory_namespace_migration_old_db(self):
        old_path = self.td / "old_memory.sqlite3"
        with closing(sqlite3.connect(old_path)) as db:
            db.execute("""
                CREATE TABLE agent_memories (
                    id TEXT PRIMARY KEY, content TEXT NOT NULL,
                    tags_json TEXT NOT NULL, importance REAL NOT NULL,
                    source TEXT NOT NULL, created_at TEXT NOT NULL,
                    expires_at TEXT,
                    access_count INTEGER NOT NULL DEFAULT 0,
                    last_accessed_at TEXT)""")
            db.execute(
                "INSERT INTO agent_memories VALUES "
                "('m1','旧记忆 Guardian','[]',0.5,'legacy',"
                "'2026-12-25T00:00:00+00:00',NULL,0,NULL)")
            db.commit()
        store = AgentMemoryStore(old_path)
        recalled = store.recall("Guardian", namespace="engineering")
        self.assertEqual(len(recalled), 1)
        self.assertEqual(recalled[0].namespace, "shared")
        self.assertEqual(store.count("shared"), 1)

    # ------------------------------------------------------ CLI/对话
    def test_cli_route_roles_pipeline(self):
        data_dir = self.td / "cli_data"
        base = [sys.executable, str(ROOT / "tools" / "collaboration.py"),
                "--data-dir", str(data_dir)]
        roles = subprocess.run(
            base + ["roles"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(roles.returncode, 0, roles.stderr)
        self.assertIn("量化研究", roles.stdout)
        route = subprocess.run(
            base + ["route", "分析 BTC 行情", "--json"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
        self.assertEqual(route.returncode, 0, route.stderr)
        payload = json.loads(route.stdout)
        self.assertEqual(payload["agent_id"], "quant_research")
        self.assertEqual(payload["mode"], "plan_only")
        pipe = subprocess.run(
            base + ["pipeline", "查看项目结构"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
        self.assertEqual(pipe.returncode, 0, pipe.stderr)
        self.assertIn("协作流水线完成", pipe.stdout)
        memory = subprocess.run(
            base + ["memory", "--json"], capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=60)
        self.assertEqual(memory.returncode, 0, memory.stderr)
        counts = json.loads(memory.stdout)["counts"]
        self.assertGreaterEqual(counts.get("engineering", 0), 1)

    def test_chat_collab_and_roles_commands(self):
        from xg_platform.agent_chat import build_chat_service
        service = build_chat_service(
            root=ROOT, data_dir=self.td / "chat_data",
            registry_path=self.registry)
        roles = service.handle_command("/roles")
        self.assertIn("智能体团队", roles)
        self.assertIn("quant_research", roles)
        reply = service.handle_command("/collab 查看项目结构")
        self.assertIn("协作流水线完成", reply)
        planned = service.handle_command("/collab 分析 BTC 行情")
        self.assertIn("planned_only", planned)
        blocked = service.handle_command("/collab 删除文件 src/x.py")
        self.assertIn("人工审批", blocked)
        self.assertIn("/collab", service.handle_command("/help"))


if __name__ == "__main__":
    unittest.main()
