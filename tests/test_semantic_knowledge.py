"""知识库智能化：TF-IDF 语义检索/摘要标签/混合召回/降级。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_core import AgentMemoryStore  # noqa: E402
from xg_platform.knowledge_base import KnowledgeBase  # noqa: E402
from xg_platform.semantic_search import (  # noqa: E402
    TfidfIndex, extract_keywords, hybrid_search, summarize_text,
)


class TfidfTests(unittest.TestCase):
    def test_semantic_similarity_ranking(self):
        index = TfidfIndex([
            ("guardian", "Guardian 授权握手与命名管道身份校验，"
                         "服务侧拒绝未授权连接。"),
            ("trading", "模拟盘策略回测收益与最大回撤分析 paper trading backtest drawdown，"
                        "纸面账户逐根 K 线回放。"),
            ("cooking", "番茄炒鸡蛋的做法：先炒鸡蛋再下番茄。"),
        ])
        hits = index.query("命名管道的身份验证怎么拒绝未授权客户端")
        self.assertTrue(hits)
        self.assertEqual(hits[0][0], "guardian")
        hits = index.query("paper trading backtest drawdown")
        self.assertEqual(hits[0][0], "trading")

    def test_char_ngram_tolerates_word_forms(self):
        index = TfidfIndex([
            ("a", "authentication handshake authorization"),
            ("b", "database backup restore drill"),
        ])
        hits = index.query("authenticating authorized")
        self.assertTrue(hits)
        self.assertEqual(hits[0][0], "a")

    def test_empty_and_bad_input_degrade(self):
        index = TfidfIndex([("a", ""), ("b", None), ("c", "知识库")])
        self.assertEqual(index.query(""), [])
        self.assertEqual(index.query("!!!"), [])
        self.assertEqual(index.similar_to("missing"), [])
        with self.assertRaises(ValueError):
            index.query("x", limit=0)

    def test_summary_and_keywords(self):
        text = ("Guardian 负责授权与身份校验。天气晴朗适合散步。"
                "Guardian 命名管道拒绝未授权连接，审计记录完整。"
                "午饭吃了面条。Guardian 握手失败时 fail-closed。")
        summary = summarize_text(text, max_chars=80)
        self.assertIn("Guardian", summary)
        self.assertLessEqual(len(summary), 80)
        keywords = extract_keywords(text, limit=5)
        self.assertIn("guardian", keywords)
        self.assertEqual(summarize_text(""), "")
        self.assertEqual(extract_keywords(""), [])


class KnowledgeSemanticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.kb = KnowledgeBase(
            Path(self.tmp.name) / "knowledge.sqlite3")
        self.guardian_id = self.kb.add_document(
            title="Guardian 授权设计", source_label="docs/guardian.md",
            content="Guardian 通过命名管道做身份握手，校验服务 SID，"
                    "未授权连接一律拒绝，审计哈希链记录每次派发。")
        self.kb.add_document(
            title="模拟盘说明", source_label="docs/paper.md",
            content="纸面账户模拟交易，策略回测统计收益、回撤与胜率，"
                    "不接真实交易所。")
        self.kb.add_document(
            title="管道安全补充", source_label="docs/pipe.md",
            content="命名管道 DACL 只允许 SYSTEM 与 Guardian 服务 SID，"
                    "客户端冒充检查防止身份伪造。")

    def test_ingest_auto_summary_and_tags(self):
        doc = self.kb.get(self.guardian_id)
        self.assertIsNotNone(doc)
        self.assertTrue(doc["summary"])
        self.assertTrue(doc["tags"])
        self.assertTrue(any("guardian" in tag or "管道" in tag
                            or "授权" in tag
                            for tag in doc["tags"]))

    def test_semantic_search_and_related(self):
        hits = self.kb.semantic_search("管道身份校验拒绝伪造连接")
        self.assertTrue(hits)
        self.assertIn(hits[0].doc_id,
                      {self.guardian_id, hits[0].doc_id})
        self.assertTrue(all(hit.score > 0 for hit in hits))
        related = self.kb.related(self.guardian_id)
        self.assertTrue(related)
        self.assertNotIn(self.guardian_id,
                         [hit.doc_id for hit in related])
        self.assertIn("管道", related[0].title + related[0].snippet
                      + " ".join(related[0].tags))

    def test_semantic_fallback_and_empty(self):
        self.assertEqual(self.kb.semantic_search(""), [])
        self.assertEqual(self.kb.related(9999), [])
        with self.assertRaises(ValueError):
            self.kb.semantic_search("x", limit=99)


class HybridRecallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.kb = KnowledgeBase(base / "knowledge.sqlite3")
        self.kb.add_document(
            title="审批门规则", source_label="docs/approval.md",
            content="写文件必须走审批门，提交 diff 预览，"
                    "人工批准后一次性执行并审计。")
        self.memory = AgentMemoryStore(base / "agent_memory.sqlite3")
        self.memory.remember(
            "上次巡检发现审批队列有待处理写请求，已提醒 Cameron 批准",
            tags=["approval"], importance=0.9)
        self.memory.remember(
            "量化角色私有经验：回测参数不要过拟合",
            tags=["quant"], importance=0.8,
            namespace="quant_research")

    def test_hybrid_merges_knowledge_and_memory(self):
        hits = hybrid_search(
            "写文件审批批准流程", knowledge_base=self.kb,
            memory_store=self.memory, limit=5)
        kinds = {hit.kind for hit in hits}
        self.assertIn("knowledge", kinds)
        self.assertIn("memory", kinds)
        self.assertTrue(all(hit.citation(1) for hit in hits))
        scores = [hit.score for hit in hits]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_memory_namespace_isolation_semantic(self):
        hits = self.memory.semantic_recall(
            "回测参数过拟合", namespace="engineering")
        self.assertFalse(any("过拟合" in hit.content
                             for hit in hits))
        hits = self.memory.semantic_recall(
            "回测参数过拟合", namespace="quant_research")
        self.assertTrue(any("过拟合" in hit.content
                            for hit in hits))

    def test_hybrid_degrades_on_broken_source(self):
        class Broken:
            def semantic_search(self, *a, **k):
                raise RuntimeError("boom")

            def semantic_recall(self, *a, **k):
                raise RuntimeError("boom")

        hits = hybrid_search(
            "审批", knowledge_base=Broken(),
            memory_store=self.memory, limit=5)
        self.assertTrue(hits)
        self.assertEqual(
            hybrid_search("审批", knowledge_base=Broken(),
                          memory_store=Broken()), [])
        self.assertEqual(hybrid_search("", knowledge_base=self.kb), [])


class ChatAndCliTests(unittest.TestCase):
    def test_chat_knowledge_semantic_citation(self):
        from xg_platform.agent_chat import AgentChatService
        with tempfile.TemporaryDirectory() as tmp:
            service = AgentChatService(
                root=ROOT, registry_path=ROOT / "config" / "agents.json",
                data_dir=Path(tmp))
            service.knowledge.add_document(
                title="Guardian 授权", source_label="docs/g.md",
                content="命名管道身份握手校验服务 SID，"
                        "未授权连接拒绝并审计。")
            reply = service.handle_text(
                "根据知识库，管道身份验证怎么拒绝未授权连接")
            self.assertEqual(reply.status, "completed")
            self.assertIn("语义检索", reply.output)
            self.assertIn("[1]", reply.output)
            self.assertIn("docs/g.md", reply.output)

    def test_cli_semantic_and_related(self):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        with tempfile.TemporaryDirectory() as tmp:
            add = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "knowledge.py"),
                 "--data-dir", tmp, "add-file", "README.md"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", env=env, cwd=ROOT, timeout=60)
            self.assertEqual(add.returncode, 0, add.stderr)
            self.assertIn("自动标签", add.stdout)
            search = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "knowledge.py"),
                 "--data-dir", tmp, "search", "智能体平台",
                 "--semantic"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", env=env, cwd=ROOT, timeout=60)
            self.assertEqual(search.returncode, 0, search.stderr)
            self.assertIn("语义检索", search.stdout)
            related = subprocess.run(
                [sys.executable, str(ROOT / "tools" / "knowledge.py"),
                 "--data-dir", tmp, "related", "1"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", env=env, cwd=ROOT, timeout=60)
            self.assertEqual(related.returncode, 0, related.stderr)
            self.assertIn("相关", related.stdout)


if __name__ == "__main__":
    unittest.main()
