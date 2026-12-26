"""v0.5 第二轮：知识版本溯源/记忆衰减建议/混合检索质量评估。

全部离线：临时目录、合成语料，不发请求、不启动 Listener/SCM。
CLI 子进程 encoding=utf-8。
"""
from __future__ import annotations

import json
import os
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

from xg_platform.agent_core import (  # noqa: E402
    AgentMemoryStore, effective_importance,
)
from xg_platform.knowledge_base import KnowledgeBase  # noqa: E402
from xg_platform.retrieval_eval import (  # noqa: E402
    evaluate_rankings, evaluate_retrieval, evaluate_sample_benchmark,
    make_case, make_cases, ndcg_at_k, precision_at_k, recall_at_k,
    reciprocal_rank,
)
from xg_platform.semantic_search import hybrid_search  # noqa: E402

NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


class KnowledgeVersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.kb = KnowledgeBase(Path(self.tmp.name) / "kb.sqlite3")

    def test_new_content_becomes_new_version_old_kept(self):
        v1 = self.kb.add_document(
            title="审批规则", source_label="docs/approval.md",
            content="写文件审批门旧规则 alphaunique 必须人工批准")
        v2 = self.kb.add_document(
            title="审批规则", source_label="docs/approval.md",
            content="写文件审批门新规则 betaunique 必须人工批准")
        self.assertNotEqual(v1, v2)
        self.assertEqual(self.kb.count(), 2)
        self.assertEqual(self.kb.current_count(), 1)
        doc1, doc2 = self.kb.get(v1), self.kb.get(v2)
        self.assertEqual((doc1["version"], doc1["is_current"]), (1, False))
        self.assertEqual((doc2["version"], doc2["is_current"]), (2, True))
        self.assertEqual(doc2["supersedes_doc_id"], v1)
        self.assertNotEqual(doc1["content_hash"], doc2["content_hash"])
        # 默认检索只看当前版：旧版独有词搜不到，显式含历史才有。
        self.assertEqual(self.kb.search("alphaunique"), [])
        self.assertEqual(self.kb.semantic_search("alphaunique 旧规则"),
                         self.kb.semantic_search(
                             "alphaunique 旧规则"))  # 不崩即可
        history_hits = self.kb.search(
            "alphaunique", include_history=True)
        self.assertEqual([h.doc_id for h in history_hits], [v1])
        self.assertFalse(history_hits[0].is_current)
        self.assertIn("历史版", history_hits[0].citation(1))
        self.assertIn("v1", history_hits[0].citation(1))
        current_hits = self.kb.search("betaunique")
        self.assertEqual(current_hits[0].version, 2)
        self.assertEqual(current_hits[0].ref_id, f"knowledge:{v2}")
        # 版本链溯源旧→新。
        chain = self.kb.history(doc_id=v2)
        self.assertEqual([c["version"] for c in chain], [1, 2])
        self.assertEqual(chain[1]["supersedes_doc_id"], v1)
        self.assertEqual(
            [c["doc_id"] for c in
             self.kb.history(source="docs/approval.md")], [v1, v2])
        self.assertEqual(self.kb.history(doc_id=9999), [])
        with self.assertRaises(ValueError):
            self.kb.history()
        with self.assertRaises(ValueError):
            self.kb.search("x", include_history="yes")

    def test_readding_old_content_reverts_current_without_new_version(self):
        v1 = self.kb.add_document(
            title="规则", source_label="docs/r.md",
            content="第一版内容 gammaunique")
        v2 = self.kb.add_document(
            title="规则", source_label="docs/r.md",
            content="第二版内容 deltaunique")
        again = self.kb.add_document(
            title="规则", source_label="docs/r.md",
            content="第一版内容 gammaunique")
        self.assertEqual(again, v1)  # 同内容不产生副本/新版本
        self.assertEqual(self.kb.count(), 2)
        self.assertTrue(self.kb.get(v1)["is_current"])
        self.assertFalse(self.kb.get(v2)["is_current"])
        self.assertEqual(
            [h.doc_id for h in self.kb.search("gammaunique")], [v1])
        self.assertEqual(self.kb.search("deltaunique"), [])

    def test_legacy_db_migration_backfills_versions(self):
        path = Path(self.tmp.name) / "legacy.sqlite3"
        # sqlite3 连接的 with 只提交/回滚不关闭，Windows 下会占住
        # 文件导致临时目录清理 WinError 32，必须 closing 显式关闭。
        with closing(sqlite3.connect(path)) as db:
            db.execute("""
                CREATE TABLE knowledge_docs (
                    doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL, source TEXT NOT NULL,
                    source_type TEXT NOT NULL, content TEXT NOT NULL,
                    summary TEXT NOT NULL, content_hash TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    UNIQUE(source, content_hash))""")
            for title, content, digest in (
                    ("旧", "旧版正文 epsilonunique", "a" * 64),
                    ("新", "新版正文 zetaunique", "b" * 64)):
                db.execute(
                    "INSERT INTO knowledge_docs(title,source,"
                    "source_type,content,summary,content_hash,"
                    "fetched_at) VALUES (?,?,?,?,?,?,?)",
                    (title, "docs/legacy.md", "document", content,
                     content, digest, "2026-12-01T00:00:00+00:00"))
            db.commit()
        kb = KnowledgeBase(path)
        chain = kb.history(source="docs/legacy.md")
        self.assertEqual(
            [(c["version"], c["is_current"]) for c in chain],
            [(1, False), (2, True)])
        self.assertEqual(kb.search("epsilonunique"), [])
        self.assertTrue(kb.search("zetaunique"))
        # 迁移后新入库继续递增版本。
        v3 = kb.add_document(
            title="更新", source_label="docs/legacy.md",
            content="第三版正文 etaunique")
        self.assertEqual(kb.get(v3)["version"], 3)


class MemoryDecayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.memory = AgentMemoryStore(
            Path(self.tmp.name) / "agent_memory.sqlite3")

    def test_effective_importance_decay_and_access_boost(self):
        fresh = effective_importance(
            0.8, created_at=NOW.isoformat(), now=NOW)
        self.assertEqual(fresh, 0.8)
        aged = effective_importance(
            0.8, created_at=(NOW - timedelta(days=90)).isoformat(),
            now=NOW, half_life_days=90)
        self.assertAlmostEqual(aged, 0.4, places=6)
        boosted = effective_importance(
            0.8, created_at=(NOW - timedelta(days=90)).isoformat(),
            access_count=10, now=NOW, half_life_days=90)
        self.assertGreater(boosted, aged)
        self.assertLessEqual(boosted, 1.0)
        # 最近访问刷新衰减锚点；坏输入降级原始重要性。
        recent_access = effective_importance(
            0.8, created_at=(NOW - timedelta(days=900)).isoformat(),
            last_accessed_at=NOW.isoformat(), now=NOW)
        self.assertEqual(recent_access, 0.8)
        self.assertEqual(effective_importance(
            0.8, created_at="not-a-date", now=NOW), 0.8)
        self.assertEqual(effective_importance(
            "bad", created_at=NOW.isoformat(), now=NOW), 0.0)

    def test_decay_report_suggests_only_never_deletes(self):
        old = self.memory.remember(
            "很久以前的低价值经验 thetaunique", importance=0.4,
            now=NOW - timedelta(days=400))
        duplicate_a = self.memory.remember(
            "重复经验内容 iotaunique", tags=["dup"], importance=0.6,
            now=NOW - timedelta(days=10))
        duplicate_b = self.memory.remember(
            "重复经验内容 iotaunique", tags=["dup"], importance=0.5,
            now=NOW - timedelta(days=9))
        expired = self.memory.remember(
            "已过期经验 kappaunique", tags=["ttl"], importance=0.7,
            ttl_days=1, now=NOW - timedelta(days=5))
        fresh = self.memory.remember(
            "新鲜重要经验 lambdaunique", tags=["fresh"],
            importance=0.9, now=NOW)
        before = self.memory.count()
        report = self.memory.decay_report(now=NOW)
        self.assertEqual(report["action"],
                         "suggestions_only_no_delete")
        self.assertEqual(report["total_memories"], 5)
        by_id = {s["memory_id"]: s for s in report["suggestions"]}
        self.assertIn("archive_candidate", by_id[old.memory_id]["reasons"])
        self.assertIn("untagged_old", by_id[old.memory_id]["reasons"])
        self.assertLess(by_id[old.memory_id]["effective_importance"],
                        0.05)
        # 重复保留重要性高者，另一条标重复。
        self.assertIn(duplicate_b.memory_id, by_id)
        self.assertIn("duplicate_content",
                      by_id[duplicate_b.memory_id]["reasons"])
        self.assertNotIn(duplicate_a.memory_id, by_id)
        self.assertIn("expired_present",
                      by_id[expired.memory_id]["reasons"])
        self.assertNotIn(fresh.memory_id, by_id)
        # 只建议：条数/原始重要性/过期行都原样保留。
        self.assertEqual(self.memory.count(), before)
        recent = {r.memory_id: r for r in self.memory.recent(
            limit=10, now=NOW)}
        self.assertEqual(recent[old.memory_id].importance, 0.4)
        self.assertLess(recent[old.memory_id].effective_importance,
                        0.05)
        self.assertIn(expired.memory_id, recent)
        with self.assertRaises(ValueError):
            self.memory.decay_report(half_life_days=0)
        with self.assertRaises(ValueError):
            self.memory.decay_report(limit=0)

    def test_decay_affects_recall_ranking_not_storage(self):
        stale = self.memory.remember(
            "审批经验 muunique 旧", tags=["approval"],
            importance=0.95, now=NOW - timedelta(days=720))
        fresh = self.memory.remember(
            "审批经验 muunique 新", tags=["approval"],
            importance=0.6, now=NOW)
        hits = self.memory.recall("muunique", now=NOW)
        self.assertEqual(hits[0].memory_id, fresh.memory_id)
        self.assertLess(hits[-1].effective_importance,
                        hits[0].effective_importance)
        self.assertEqual(hits[-1].importance, 0.95)  # 原始不改写
        self.assertEqual(stale.importance, 0.95)


class RetrievalEvalTests(unittest.TestCase):
    def test_metrics_pure_functions(self):
        relevant = {"a": 2.0, "b": 1.0}
        ranking = ["x", "a", "b"]
        self.assertEqual(recall_at_k(ranking, relevant, 1), 0.0)
        self.assertEqual(recall_at_k(ranking, relevant, 3), 1.0)
        self.assertAlmostEqual(precision_at_k(ranking, relevant, 3),
                               2 / 3, places=6)
        self.assertEqual(reciprocal_rank(ranking, relevant), 0.5)
        self.assertEqual(ndcg_at_k(["a", "b"], relevant, 2), 1.0)
        self.assertLess(ndcg_at_k(["b", "a"], relevant, 2), 1.0)
        self.assertEqual(reciprocal_rank([], relevant), 0.0)

    def test_case_validation(self):
        case = make_case("查询", ["knowledge:1"])
        self.assertEqual(case.relevant_map(), {"knowledge:1": 1.0})
        for bad in (("", ["a"]), ("q", []), ("q", {"a": 0}),
                    ("q", {"a": float("nan")}), ("q", [123])):
            with self.assertRaises(ValueError, msg=str(bad)):
                make_case(*bad)
        with self.assertRaises(ValueError):
            make_cases([])
        with self.assertRaises(ValueError):
            evaluate_rankings([case], [], ks=(1,))
        with self.assertRaises(ValueError):
            evaluate_rankings([case], [["a"]], ks=(0,))

    def test_evaluate_rankings_averages_and_missed(self):
        cases = [make_case("q1", {"a": 1}), make_case("q2", {"b": 1})]
        report = evaluate_rankings(
            cases, [["a", "x"], ["x", "y"]], ks=(1, 2))
        self.assertEqual(report["metrics"]["recall@1"], 0.5)
        self.assertEqual(report["metrics"]["mrr"], 0.5)
        self.assertEqual(report["per_query"][1]["missed"], ["b"])

    def test_sample_benchmark_hybrid_recalls_memory(self):
        report = evaluate_sample_benchmark()
        self.assertEqual(report["benchmark"], "synthetic_sample")
        self.assertEqual(report["queries"], 6)
        modes = report["modes"]
        self.assertEqual(set(modes), {"keyword", "semantic", "hybrid"})
        # 混合模式能召回记忆标注，Recall@10 应为满分且不劣于单源。
        self.assertEqual(modes["hybrid"]["metrics"]["recall@10"], 1.0)
        self.assertGreaterEqual(
            modes["hybrid"]["metrics"]["recall@10"],
            modes["keyword"]["metrics"]["recall@10"])
        self.assertEqual(report["best_mode_by_recall"], "hybrid")
        for mode in modes.values():
            self.assertFalse(mode["degraded"])
            self.assertGreater(mode["metrics"]["mrr"], 0.5)

    def test_evaluate_retrieval_degrades_broken_source(self):
        class Broken:
            def search(self, *a, **k):
                raise RuntimeError("boom")

            def semantic_search(self, *a, **k):
                raise RuntimeError("boom")

        report = evaluate_retrieval(
            [{"query": "审批", "relevant": ["knowledge:1"]}],
            knowledge_base=Broken(), ks=(1, 5))
        self.assertTrue(report["modes"]["keyword"]["degraded"])
        self.assertEqual(
            report["modes"]["keyword"]["metrics"]["recall@5"], 0.0)

    def test_hybrid_hits_carry_ref_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            kb = KnowledgeBase(base / "kb.sqlite3")
            doc = kb.add_document(
                title="审批门", source_label="docs/a.md",
                content="写文件审批门人工批准后执行审计")
            memory = AgentMemoryStore(base / "m.sqlite3")
            record = memory.remember(
                "审批队列待处理写请求提醒", tags=["approval"],
                importance=0.9)
            hits = hybrid_search(
                "审批批准", knowledge_base=kb, memory_store=memory)
            refs = {hit.ref_id for hit in hits}
            self.assertIn(f"knowledge:{doc}", refs)
            self.assertIn(f"memory:{record.memory_id}", refs)
            knowledge_hit = next(
                h for h in hits if h.kind == "knowledge")
            self.assertEqual(knowledge_hit.version, 1)
            self.assertTrue(knowledge_hit.is_current)
            self.assertIn("v1", knowledge_hit.citation(1))


class CliTests(unittest.TestCase):
    def run_cli(self, *args, data_dir):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT / "src")
        return subprocess.run(
            [sys.executable, str(ROOT / "tools" / "knowledge.py"),
             "--data-dir", str(data_dir), *args],
            capture_output=True, text=True, encoding="utf-8",
            cwd=ROOT, env=env, timeout=60)

    def test_cli_history_show_decay_eval(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            kb = KnowledgeBase(data_dir / "knowledge.sqlite3")
            kb.add_document(title="规则", source_label="docs/r.md",
                            content="第一版 nuunique")
            v2 = kb.add_document(title="规则", source_label="docs/r.md",
                                 content="第二版 xiunique")
            memory = AgentMemoryStore(
                data_dir / "agent_memory.sqlite3")
            memory.remember("陈旧经验 omicronunique", importance=0.3,
                            now=NOW - timedelta(days=400))

            result = self.run_cli("history", str(v2), data_dir=data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("版本链", result.stdout)
            self.assertIn("v2", result.stdout)
            self.assertIn("当前版", result.stdout)

            result = self.run_cli("show", str(v2), data_dir=data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("内容哈希", result.stdout)
            self.assertIn(f"knowledge:{v2}", result.stdout)

            result = self.run_cli("show", "9999", data_dir=data_dir)
            self.assertEqual(result.returncode, 2)

            result = self.run_cli(
                "memory-decay", "--json", data_dir=data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["action"],
                             "suggestions_only_no_delete")
            self.assertGreaterEqual(report["flagged"], 1)

            result = self.run_cli("eval", "--sample", data_dir=data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Recall@", result.stdout)
            self.assertIn("hybrid", result.stdout)

            result = self.run_cli(
                "eval", "--sample", "--json", data_dir=data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(result.stdout)["benchmark"],
                "synthetic_sample")

            result = self.run_cli(
                "search", "nuunique", data_dir=data_dir)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("无命中", result.stdout)
            result = self.run_cli(
                "search", "nuunique", "--include-history",
                data_dir=data_dir)
            self.assertIn("历史版", result.stdout)


if __name__ == "__main__":
    unittest.main()
