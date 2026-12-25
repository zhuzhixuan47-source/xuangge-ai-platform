"""对话上下文/意图理解/主动建议测试（规则驱动、全离线、零成本）。"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from xg_platform.agent_chat import build_chat_service
from xg_platform.conversation import (
    ConversationContext, ConversationStore, detect_clarification,
    detect_negation, resolve_references, split_compound,
    suggest_next_steps)

ROOT = Path(__file__).resolve().parents[1]


def write_registry(path: Path):
    path.write_text(json.dumps({"schema_version": 1, "agents": [
        {"id": "commander", "name": "总指挥", "enabled": True,
         "mode": "orchestrator",
         "permissions": ["task.route", "task.summarize",
                         "memory.read", "memory.write"]},
        {"id": "engineering", "name": "研发工程", "enabled": False,
         "mode": "specialist",
         "permissions": ["project.read", "project.write",
                         "tests.run"]},
        {"id": "safety_supervisor", "name": "安全监督",
         "enabled": True, "mode": "policy",
         "permissions": ["task.review", "task.block",
                         "memory.read"]},
    ]}), encoding="utf-8")


class ConversationUnitTests(unittest.TestCase):
    def test_split_compound(self):
        self.assertEqual(
            split_compound("先查看项目结构，再读取 README.md"),
            ["查看项目结构", "读取 README.md"])
        self.assertEqual(
            split_compound("查看项目结构然后查看系统信息"),
            ["查看项目结构", "查看系统信息"])
        self.assertEqual(
            split_compound("查看项目结构；查看 git 状态；生成报告"),
            ["查看项目结构", "查看 git 状态", "生成报告"])
        self.assertEqual(split_compound("查看项目结构"),
                         ["查看项目结构"])
        # 代码整体不拆（分号在代码里）。
        self.assertEqual(
            split_compound("运行代码：print(1); print(2)"),
            ["运行代码：print(1); print(2)"])
        # 普通问句不误拆。
        self.assertEqual(
            split_compound("根据知识库，写操作怎么审批？"),
            ["根据知识库，写操作怎么审批？"])

    def test_detect_negation(self):
        self.assertEqual(detect_negation("算了").kind, "cancel")
        self.assertEqual(detect_negation("不用了").kind, "cancel")
        negated = detect_negation("不要生成报告")
        self.assertEqual(negated.kind, "negated")
        self.assertEqual(negated.negated_part, "生成报告")
        mixed = detect_negation("不要生成报告，查看 git 状态")
        self.assertEqual(mixed.kind, "negated_then_rest")
        self.assertEqual(mixed.rest, "查看 git 状态")
        self.assertIsNone(detect_negation("查看项目结构"))
        self.assertIsNone(detect_negation("别忘了查看项目结构"))

    def test_detect_clarification(self):
        self.assertEqual(detect_clarification("读取文件").kind,
                         "file_path")
        self.assertEqual(detect_clarification("搜索").kind,
                         "search_query")
        self.assertEqual(detect_clarification("跑测试").kind,
                         "test_path")
        self.assertEqual(detect_clarification("分析数据").kind,
                         "csv_path")
        self.assertEqual(detect_clarification("帮我看看").kind,
                         "vague")
        # 参数齐全不澄清。
        self.assertIsNone(detect_clarification("读取 README.md"))
        self.assertIsNone(
            detect_clarification("搜索包含 Guardian 的文件"))
        self.assertIsNone(detect_clarification("查看项目结构"))
        self.assertIsNone(
            detect_clarification("跑测试 tests/test_skills.py"))

    def test_resolve_references(self):
        ctx = ConversationContext(
            last_path="docs/AGENT_RUNTIME.md", last_dir="docs",
            last_query="Guardian")
        resolved, notes, clarification = resolve_references(
            "解析刚才那个文件", ctx)
        self.assertIsNone(clarification)
        self.assertIn("docs/AGENT_RUNTIME.md", resolved)
        self.assertTrue(notes)
        resolved, _, _ = resolve_references("查看那个目录", ctx)
        self.assertIn("docs", resolved)
        # 无上下文时澄清而非乱猜。
        _, _, clarification = resolve_references(
            "读取刚才那个文件", ConversationContext())
        self.assertEqual(clarification.kind, "file_path")

    def test_suggest_next_steps(self):
        suggestions = suggest_next_steps(
            status="completed", action="execute",
            tool_id="project.list_directory",
            pending_approvals=2, unack_alerts=1)
        self.assertTrue(any("待审批" in s for s in suggestions))
        self.assertTrue(any("告警" in s for s in suggestions))
        self.assertLessEqual(len(suggestions), 3)
        failed = suggest_next_steps(
            status="failed", action="execute", tool_id="x")
        self.assertTrue(any("/health" in s for s in failed))
        blocked = suggest_next_steps(
            status="blocked_write", action="blocked_write",
            tool_id=None)
        self.assertTrue(any("审批门" in s for s in blocked))

    def test_store_roundtrip_and_validation(self):
        with tempfile.TemporaryDirectory() as td:
            store = ConversationStore(Path(td) / "agent_state.sqlite3")
            ctx = ConversationContext(
                session_id="s1", last_path="README.md",
                turn_count=3,
                pending_clarification={"kind": "file_path",
                                       "question": "哪个？",
                                       "original_text": "读取文件"})
            store.save(ctx)
            loaded = store.load("s1")
            self.assertEqual(loaded.last_path, "README.md")
            self.assertEqual(loaded.turn_count, 3)
            self.assertEqual(
                loaded.pending_clarification["kind"], "file_path")
            store.reset("s1")
            self.assertIsNone(store.load("s1").last_path)
            with self.assertRaises(ValueError):
                store.load("../evil")


class ConversationServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        td = Path(self.temp.name)
        self.registry = td / "agents.json"
        write_registry(self.registry)
        self.data = td / "data"
        self.service = build_chat_service(
            root=ROOT, data_dir=self.data,
            registry_path=self.registry)

    def test_multi_turn_reference_and_recall(self):
        first = self.service.handle_text("读取 README.md")
        self.assertEqual(first.status, "completed")
        second = self.service.handle_text("解析刚才那个文件")
        self.assertEqual(second.status, "completed")
        self.assertEqual(second.tool_id, "doc.parse")
        self.assertIn("README.md", second.summary)
        recall = self.service.handle_text("上一个任务结果怎么样")
        self.assertEqual(recall.action, "recall")
        self.assertIn("解析", recall.summary)
        repeat = self.service.handle_text("再来一次")
        self.assertEqual(repeat.status, "completed")
        self.assertEqual(repeat.tool_id, "doc.parse")

    def test_session_persistence_and_recovery(self):
        self.service.handle_text("读取 README.md")
        self.service.handle_text("读取文件")  # 进入待澄清
        # 新服务实例同 data/session：上下文与待澄清都恢复。
        restored = build_chat_service(
            root=ROOT, data_dir=self.data,
            registry_path=self.registry)
        self.assertEqual(restored.context.last_path, "README.md")
        self.assertIsNotNone(restored.context.pending_clarification)
        reply = restored.handle_text("docs/PLATFORM_FIXTURE.md")
        self.assertEqual(reply.status, "completed")
        self.assertEqual(reply.tool_id, "project.read_text")
        # 指代在恢复后仍可用。
        reply = restored.handle_text("解析刚才那个文件")
        self.assertEqual(reply.status, "completed")
        self.assertIn("PLATFORM_FIXTURE", reply.summary)
        # /context 与 /new。
        self.assertIn("PLATFORM_FIXTURE",
                      restored.handle_command("/context"))
        self.assertIn("新会话", restored.handle_command("/new"))
        self.assertIsNone(restored.context.last_path)
        clarify = restored.handle_text("读取刚才那个文件")
        self.assertEqual(clarify.status, "needs_clarification")

    def test_clarification_flow_and_cancel(self):
        reply = self.service.handle_text("读取文件")
        self.assertEqual(reply.status, "needs_clarification")
        self.assertIn("哪个文件", reply.clarification)
        self.assertEqual(self.service.tasks.count(), 0)  # 未乱猜执行
        reply = self.service.handle_text("README.md")
        self.assertEqual(reply.status, "completed")
        self.assertEqual(reply.tool_id, "project.read_text")
        # 搜索澄清：回答关键词。
        reply = self.service.handle_text("搜索")
        self.assertEqual(reply.status, "needs_clarification")
        reply = self.service.handle_text("CompositeAgentService")
        self.assertEqual(reply.status, "completed")
        self.assertEqual(reply.tool_id, "project.grep_files")
        # 待澄清时取消。
        self.service.handle_text("帮我看看")
        reply = self.service.handle_text("算了")
        self.assertEqual(reply.status, "cancelled")
        self.assertIsNone(self.service.context.pending_clarification)

    def test_compound_execution_and_clarification_resume(self):
        reply = self.service.handle_text(
            "先查看项目结构，再查看系统信息")
        self.assertEqual(reply.action, "compound")
        self.assertEqual(reply.status, "completed")
        self.assertIn("2 步", reply.summary)
        self.assertEqual(self.service.tasks.count(), 2)
        # 复合中途澄清，回答后续跑剩余步骤。
        reply = self.service.handle_text(
            "先读取文件，再查看 git 状态")
        self.assertEqual(reply.status, "needs_clarification")
        reply = self.service.handle_text("README.md")
        self.assertEqual(reply.status, "completed")
        self.assertIn("继续复合指令剩余步骤", reply.summary)

    def test_negation_not_executed(self):
        reply = self.service.handle_text("不要生成报告")
        self.assertEqual(reply.status, "cancelled")
        self.assertEqual(self.service.tasks.count(), 0)
        self.assertFalse(
            (self.data / "reports" / "platform_report.md").exists())
        reply = self.service.handle_text("不要删除 README.md")
        self.assertEqual(reply.status, "cancelled")
        # 否定+正向：只执行正向部分。
        reply = self.service.handle_text(
            "不要生成报告，查看 git 状态")
        self.assertEqual(reply.status, "completed")
        self.assertEqual(reply.tool_id, "project.git_status")
        self.assertIn("已跳过被否定", reply.summary)

    def test_proactive_suggestions_with_pending_approval(self):
        db_path = self.data / "approvals.sqlite3"
        with closing(sqlite3.connect(db_path)) as db:
            db.execute(
                "CREATE TABLE write_requests (request_id TEXT, "
                "agent_id TEXT, path TEXT, summary TEXT, status TEXT, "
                "created_at TEXT, expires_at TEXT)")
            db.execute(
                "INSERT INTO write_requests VALUES ('r1','engineering',"
                "'docs/x.md','改文档','pending','2026-12-25T00:00:00',"
                "'2026-12-25T01:00:00')")
            db.commit()
        reply = self.service.handle_text("查看项目结构")
        self.assertEqual(reply.status, "completed")
        self.assertTrue(any("待审批" in s
                            for s in reply.suggestions))
        self.assertIn("下一步建议", reply.render())
        payload = reply.to_dict()
        self.assertTrue(payload["suggestions"])

    def test_cli_session_recovery(self):
        def run_cli(*args):
            return subprocess.run(
                [sys.executable, str(ROOT / "tools" / "agent_chat.py"),
                 "--data-dir", str(self.data),
                 "--registry", str(self.registry), *args],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)
        first = run_cli("读取", "README.md")
        self.assertEqual(first.returncode, 0, first.stderr)
        # 一次性调用之间靠持久化会话恢复指代。
        second = run_cli("--json", "解析刚才那个文件")
        self.assertEqual(second.returncode, 0, second.stderr)
        payload = json.loads(second.stdout)
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["tool_id"], "doc.parse")
        # 澄清也是一次性调用的正常对话结果（退出码 0）。
        third = run_cli("--session", "other", "读取文件")
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertIn("哪个文件", third.stdout)


if __name__ == "__main__":
    unittest.main()
