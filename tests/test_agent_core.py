"""智能体核心三件套测试：多角色协作 / DAG 调度 / 长期记忆。"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xg_platform.agent_core import (
    AgentMemoryStore, CompositeAgentService, CoordinationAudit,
    DagScheduler, MockPlanner, MultiAgentCoordinator, NodeExecutionError,
    NodeSpec, RolePermissionError, TaskEnvelope, validate_dag,
)
from xg_platform.agent_runtime import AgentRuntime
from xg_platform.readonly_agent_loop import (
    ReadOnlyAgentLoop, create_offline_readonly_tool_gateway,
)


def write_registry(path: Path):
    path.write_text(json.dumps({"schema_version": 1, "agents": [
        {"id": "commander", "name": "总经理", "enabled": True,
         "mode": "orchestrator",
         "permissions": ["task.route", "task.summarize",
                         "memory.read", "memory.write"]},
        {"id": "engineering", "name": "研发工程", "enabled": True,
         "mode": "specialist", "permissions": ["project.read"]},
        {"id": "safety_supervisor", "name": "审计员", "enabled": True,
         "mode": "policy", "permissions": ["task.review", "memory.read"]},
    ]}), encoding="utf-8")


class AgentCoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        td = Path(self.temp.name)
        self.registry = td / "agents.json"
        write_registry(self.registry)
        self.runtime = AgentRuntime(self.registry)
        self.memory = AgentMemoryStore(td / "memory.sqlite3")
        self.coord_audit = CoordinationAudit(td / "coord.sqlite3")
        self.coordinator = MultiAgentCoordinator(
            self.runtime, self.coord_audit)
        gateway = create_offline_readonly_tool_gateway(
            audit_database=td / "tool_audit.sqlite3",
            agents=self.runtime.agents)
        self.loop = ReadOnlyAgentLoop(
            agent_runtime=self.runtime, tool_gateway=gateway)
        self.service = CompositeAgentService(
            runtime=self.runtime, readonly_loop=self.loop,
            memory=self.memory, coordinator=self.coordinator)

    # ---------------------------------------------------------- 记忆
    def test_memory_recall_scoring_tags_and_expiry(self):
        now = datetime.now(timezone.utc)
        self.memory.remember("Guardian 生命周期审查结论 PASS",
                             tags=["guardian"], importance=0.9, now=now)
        self.memory.remember("无关的午餐记录", tags=["life"], now=now)
        expiring = self.memory.remember(
            "Guardian 临时笔记", tags=["guardian"], ttl_days=1, now=now)
        hits = self.memory.recall("Guardian 审查", tags=["guardian"],
                                  now=now)
        self.assertGreaterEqual(len(hits), 2)
        self.assertIn("生命周期", hits[0].content)
        later = now + timedelta(days=2)
        hits2 = self.memory.recall("Guardian", now=later)
        self.assertNotIn(expiring.memory_id,
                         [h.memory_id for h in hits2])
        self.assertEqual(self.memory.count(), 2)

    def test_memory_validation(self):
        with self.assertRaises(ValueError):
            self.memory.remember("  ")
        with self.assertRaises(ValueError):
            self.memory.remember("x", importance=2)

    # ---------------------------------------------------------- 协作
    def test_auditor_cannot_delegate_or_receive_execution(self):
        with self.assertRaises(RolePermissionError):
            self.coordinator.delegate(TaskEnvelope(
                envelope_id="e1", from_role="auditor",
                to_role="general_manager", goal="执行写操作",
                capability="project.write", acceptance=("完成",)))
        with self.assertRaises(RolePermissionError):
            self.coordinator.delegate(TaskEnvelope(
                envelope_id="e2", from_role="general_manager",
                to_role="auditor", goal="改代码",
                capability="project.write", acceptance=("完成",)))
        events = [e["event"] for e in self.coord_audit.events()]
        self.assertEqual(events, ["delegate_denied", "delegate_denied"])

    def test_audit_review_pass_and_fail(self):
        envelope = TaskEnvelope(
            envelope_id="e3", from_role="general_manager",
            to_role="auditor", goal="复核", capability="task.review",
            acceptance=("产出非空", "有审计"))
        self.coordinator.delegate(envelope)
        ok = self.coordinator.audit_review(
            envelope, output="result", audit_id="a1")
        self.assertEqual(ok.verdict, "PASS")
        bad = self.coordinator.audit_review(
            envelope, output="", audit_id=None)
        self.assertEqual(bad.verdict, "FAIL")

    def test_envelope_requires_acceptance(self):
        with self.assertRaises(ValueError):
            TaskEnvelope(envelope_id="e", from_role="general_manager",
                         to_role="auditor", goal="g",
                         capability="task.review")

    # ---------------------------------------------------------- DAG
    def test_dag_validation_cycle_and_unknown_dep(self):
        with self.assertRaises(ValueError):
            validate_dag((
                NodeSpec("a", "A", "commander", "task.route",
                         depends_on=("b",)),
                NodeSpec("b", "B", "commander", "task.route",
                         depends_on=("a",))))
        with self.assertRaises(ValueError):
            validate_dag((NodeSpec("a", "A", "commander", "task.route",
                                   depends_on=("ghost",)),))

    def test_dag_retry_skip_and_fail_fast(self):
        attempts = {"flaky": 0}

        def executor(node, outcomes):
            if node.node_id == "flaky":
                attempts["flaky"] += 1
                if attempts["flaky"] < 3:
                    raise NodeExecutionError("transient")
                return "ok", None
            if node.node_id == "bad":
                raise NodeExecutionError("boom", retryable=False)
            return node.node_id, None

        nodes = (
            NodeSpec("flaky", "重试", "commander", "task.route",
                     max_retries=2),
            NodeSpec("bad", "失败", "commander", "task.route"),
            NodeSpec("child", "依赖失败者", "commander", "task.route",
                     depends_on=("bad",)),
            NodeSpec("free", "独立", "commander", "task.route"),
        )
        outcomes = DagScheduler(executor).run(nodes)
        self.assertEqual(outcomes["flaky"].state, "succeeded")
        self.assertEqual(outcomes["flaky"].attempts, 3)
        self.assertEqual(outcomes["bad"].state, "failed")
        self.assertEqual(outcomes["child"].state, "skipped")
        self.assertEqual(outcomes["free"].state, "succeeded")
        self.assertEqual(outcomes["flaky"].history,
                         ["running", "succeeded"])

        fast = DagScheduler(executor).run((
            NodeSpec("bad", "失败", "commander", "task.route",
                     on_failure="fail_fast"),
            NodeSpec("free", "独立", "commander", "task.route"),
        ))
        self.assertEqual(fast["free"].state, "skipped")

    def test_dag_continue_policy_runs_dependents(self):
        def executor(node, outcomes):
            if node.node_id == "bad":
                raise NodeExecutionError("boom", retryable=False)
            return "ran", None

        outcomes = DagScheduler(executor).run((
            NodeSpec("bad", "失败", "commander", "task.route",
                     on_failure="continue"),
            NodeSpec("child", "子", "commander", "task.route",
                     depends_on=("bad",)),
        ))
        self.assertEqual(outcomes["child"].state, "succeeded")

    def test_mock_planner_shape(self):
        nodes = MockPlanner().decompose(
            goal="读 README", tool_id="project.read_text",
            arguments={"path": "README.md"})
        self.assertEqual([n.node_id for n in nodes],
                         ["execute", "summarize", "audit"])
        self.assertEqual(nodes[2].depends_on, ("execute", "summarize"))

    # ---------------------------------------------------------- 端到端
    def test_composite_end_to_end_and_memory_recall_second_run(self):
        first = self.service.run_composite(
            task_id="t1", goal="读取 README 了解项目结构",
            tool_id="project.read_text",
            arguments={"path": "README.md"}, tags=["readme"])
        self.assertEqual(first.status, "completed")
        self.assertEqual(first.verdict, "PASS")
        self.assertEqual(first.node_states,
                         {"execute": "succeeded",
                          "summarize": "succeeded",
                          "audit": "succeeded"})
        self.assertTrue(first.audit_id)
        self.assertTrue(first.stored_memory_id)
        self.assertEqual(first.recalled_memory_ids, ())

        second = self.service.run_composite(
            task_id="t2", goal="再次读取 README 了解项目结构",
            tool_id="project.read_text",
            arguments={"path": "README.md"}, tags=["readme"])
        self.assertEqual(second.status, "completed")
        self.assertIn(first.stored_memory_id,
                      second.recalled_memory_ids)

        events = [e["event"] for e in self.coord_audit.events()]
        self.assertIn("delegated", events)
        self.assertIn("audit_review", events)

    def test_composite_write_tool_fails_closed_no_memory(self):
        result = self.service.run_composite(
            task_id="t3", goal="写文件", tool_id="project.write_text",
            arguments={"path": "x.md"})
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.node_states["execute"], "failed")
        self.assertEqual(result.node_states["audit"], "skipped")
        self.assertIsNone(result.stored_memory_id)
        self.assertEqual(self.memory.count(), 0)


if __name__ == "__main__":
    unittest.main()
