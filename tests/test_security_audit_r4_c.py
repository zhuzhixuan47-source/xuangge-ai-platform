"""安全审计 R4 路线 C 回归：审计链锚点/身份审计/知识溯源/评估只读。

覆盖 H1 NULL 洗白、H2 检查点（尾删/删库/重算/NULL 插入）、
M1 identity 先审计、M2 结构化预览、M3 来源类型版本分组与
回退门槛、M4 读时复验、M5 add-file fd 限长/硬链接、
M6 评估只读，及低危顺手项。全部离线临时目录。
CLI 子进程 encoding=utf-8，sqlite 一律 closing。
"""
from __future__ import annotations

import hashlib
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

from xg_platform.agent_core import AgentMemoryStore  # noqa: E402
from xg_platform.federation import (  # noqa: E402
    FEDERATION_AUDIT_FIELDS, FederationAuditLog, FederationError,
    create_identity)
from xg_platform.knowledge_base import (  # noqa: E402
    KnowledgeBase, knowledge_stats)
from xg_platform.observability import (  # noqa: E402
    _row_hash, chain_values, checkpoint_paths, ensure_chain_columns,
    verify_audit_chains, verify_chain)
from xg_platform.retrieval_eval import (  # noqa: E402
    EvalCase, evaluate_retrieval, recall_at_k)

NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def _run_cli(script: str, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, str(ROOT / "tools" / script), *args],
        capture_output=True, text=True, encoding="utf-8",
        cwd=ROOT, env=env, timeout=60)


class AuditChainAnchorTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name) / "data"
        self.log = FederationAuditLog.for_data_dir(self.data)
        self.peer = create_identity(
            "对端", secret=hashlib.sha256(b"peer-r4c").digest(),
            now=NOW)

    def _record(self, count=3):
        for _ in range(count):
            self.log.record(
                "share_evaluated", decision="denied",
                peer_instance=self.peer.instance_id,
                detail="namespace=shared reason_code=denied")

    def test_readonly_construction_list_verify_no_files(self):
        missing = Path(self._tmp.name) / "nope" / "data"
        log = FederationAuditLog.for_data_dir(missing)
        self.assertEqual(log.list(), [])
        result = log.verify()
        self.assertTrue(result["ok"])
        self.assertFalse(result["available"])
        self.assertFalse(log.has_event("identity_initialized"))
        self.assertFalse(missing.exists())  # 不建目录/库
        proc = _run_cli("federation.py", "--data-dir", str(missing),
                        "status", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(missing.exists())
        proc = _run_cli("federation.py", "--data-dir", str(missing),
                        "audit-verify", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(missing.exists())

    def test_h1_null_row_not_backfilled_and_append_refused(self):
        self._record(2)
        with closing(sqlite3.connect(self.log.db_path)) as db:
            db.execute(
                "INSERT INTO federation_audit(audit_id,at,event,"
                "peer_instance,decision,detail_preview,"
                "detail_digest) VALUES ('fed-forged',"
                "'2026-12-26T00:00:00+00:00','share_evaluated','',"
                "'allowed','namespace=shared','x')")
            db.commit()
            # ensure 不回填洗白（链列已存在）
            ensure_chain_columns(
                db, "federation_audit", FEDERATION_AUDIT_FIELDS)
            db.commit()
            row = db.execute(
                "SELECT chain_seq,row_hash FROM federation_audit "
                "WHERE audit_id='fed-forged'").fetchone()
            self.assertEqual(row, (None, None))
            with self.assertRaises(ValueError):
                chain_values(db, "federation_audit", {})
        result = self.log.verify()
        self.assertFalse(result["ok"])
        self.assertTrue(any("NULL" in i for i in result["issues"]))
        with self.assertRaises(FederationError):
            self._record(1)

    def test_h1_legacy_backfill_only_on_column_creation(self):
        path = Path(self._tmp.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE coordination_audit ("
                "id INTEGER PRIMARY KEY, at TEXT, event TEXT, "
                "from_role TEXT, to_role TEXT, envelope_id TEXT, "
                "detail TEXT)")
            db.execute(
                "INSERT INTO coordination_audit VALUES "
                "(1,'2026-12-25T00:00:00+00:00','old','a','b','e','d')")
            db.commit()
            self.assertTrue(ensure_chain_columns(
                db, "coordination_audit",
                ("at", "event", "from_role", "to_role",
                 "envelope_id", "detail")))
            db.commit()
            self.assertFalse(ensure_chain_columns(
                db, "coordination_audit",
                ("at", "event", "from_role", "to_role",
                 "envelope_id", "detail")))
            result = verify_chain(
                db, "coordination_audit",
                ("at", "event", "from_role", "to_role",
                 "envelope_id", "detail"))
            self.assertTrue(result["ok"], result)

    def test_h2_tail_delete_detected_and_append_refused(self):
        self._record(3)
        self.assertTrue(self.log.verify()["ok"])
        with closing(sqlite3.connect(self.log.db_path)) as db:
            db.execute(
                "DELETE FROM federation_audit WHERE chain_seq=3")
            db.commit()
        self.assertFalse(self.log.verify()["ok"])
        chains = {c["table"]: c
                  for c in verify_audit_chains(self.data)}
        self.assertFalse(chains["federation_audit"]["ok"])
        with self.assertRaises(FederationError):
            self._record(1)

    def test_h2_delete_db_with_checkpoint_detected(self):
        self._record(2)
        self.log.db_path.unlink()
        result = self.log.verify()
        self.assertFalse(result["available"])
        self.assertFalse(result["ok"])
        chains = {c["table"]: c
                  for c in verify_audit_chains(self.data)}
        self.assertFalse(chains["federation_audit"]["ok"])
        proc = _run_cli("federation.py", "--data-dir", str(self.data),
                        "audit-verify", "--json")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_h2_whole_chain_recompute_detected_by_checkpoint(self):
        self._record(3)
        with closing(sqlite3.connect(self.log.db_path)) as db:
            db.row_factory = sqlite3.Row
            db.execute(
                "UPDATE federation_audit SET decision='allowed' "
                "WHERE chain_seq=1")
            rows = db.execute(
                "SELECT * FROM federation_audit ORDER BY chain_seq"
            ).fetchall()
            prev = "0" * 64
            for row in rows:
                payload = {f: row[f]
                           for f in FEDERATION_AUDIT_FIELDS}
                digest = _row_hash(prev, row["chain_seq"], payload)
                db.execute(
                    "UPDATE federation_audit SET prev_hash=?, "
                    "row_hash=? WHERE chain_seq=?",
                    (prev, digest, row["chain_seq"]))
                prev = digest
            db.commit()
            # 无锚点链校验本身通过（重算自洽），检查点识破。
            bare = verify_chain(
                db, "federation_audit", FEDERATION_AUDIT_FIELDS)
            self.assertTrue(bare["ok"], bare)
        self.assertFalse(self.log.verify()["ok"])

    def test_h2_old_db_without_checkpoint_migrates_on_record(self):
        self._record(2)
        checkpoint, key = checkpoint_paths(self.log.db_path)
        checkpoint.unlink()
        key.unlink()
        result = self.log.verify()
        self.assertFalse(result["ok"])  # 有行无检查点报 issue
        self.assertTrue(any("检查点" in i
                            for i in result["issues"]))
        self._record(1)  # 校验链后建检查点迁移
        self.assertTrue(checkpoint.is_file())
        self.assertTrue(self.log.verify()["ok"])
        if os.name == "posix":
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)

    def test_h2_checkpoint_tamper_and_low_entropy_key(self):
        self._record(1)
        checkpoint, key = checkpoint_paths(self.log.db_path)
        payload = json.loads(checkpoint.read_text(encoding="utf-8"))
        payload["rows"] = 99
        checkpoint.write_text(json.dumps(payload), encoding="utf-8")
        self.assertFalse(self.log.verify()["ok"])
        self._record_checkpoint_restore(checkpoint)
        key.write_bytes(b"A" * 32)
        if os.name == "posix":
            os.chmod(key, 0o600)
        self.assertFalse(self.log.verify()["ok"])

    def _record_checkpoint_restore(self, checkpoint):
        # 用新日志重建合法检查点：删检查点+密钥走迁移口径。
        _cp, key = checkpoint_paths(self.log.db_path)
        checkpoint.unlink()
        key.unlink()
        self._record(1)
        self.assertTrue(self.log.verify()["ok"])

    def test_verify_chain_bad_types_report_not_crash(self):
        path = Path(self._tmp.name) / "bad.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.execute(
                "CREATE TABLE t (at TEXT, event TEXT, "
                "chain_seq, prev_hash, row_hash)")
            db.execute(
                "INSERT INTO t VALUES ('x','y','not-int',123,X'00ff')")
            db.execute(
                "INSERT INTO t VALUES ('x','y',NULL,NULL,NULL)")
            db.commit()
            result = verify_chain(db, "t", ("at", "event"))
        self.assertFalse(result["ok"])
        self.assertTrue(result["issues"])

    def test_m2_structured_preview(self):
        row = self.log.record(
            "share_evaluated", decision="denied",
            detail="namespace=shared\n这是无标签敏感原文\t"
                   "capability=project.read 随便什么话")
        preview = row["detail_preview"]
        self.assertIn("namespace=shared", preview)
        self.assertIn("capability=project.read", preview)
        self.assertNotIn("敏感原文", preview)
        self.assertNotIn("\n", preview)
        self.assertNotIn("\t", preview)
        bad = self.log.record_delegation_evaluation(
            {"delegation_id": "evil\ninjected",
             "capability": "code.run;rm",
             "from_instance": self.peer.instance_id},
            {"decision": "rejected",
             "reason": "原文理由不应入链 sensitive-reason"})
        self.assertIn("delegation=<invalid>", bad["detail_preview"])
        self.assertIn("capability=<invalid>", bad["detail_preview"])
        self.assertNotIn("sensitive-reason", bad["detail_preview"])
        share = self.log.record_share_evaluation(
            self.peer.instance_id, "bad namespace\nx",
            {"allowed": False, "reason": "原文"})
        self.assertIn("namespace=<invalid>", share["detail_preview"])


class IdentityAuditFirstTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.data = Path(self._tmp.name) / "data"

    def test_m1_init_audited_and_backfill_when_audit_lost(self):
        proc = _run_cli("federation.py", "--data-dir", str(self.data),
                        "identity", "--init", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        identity_file = self.data / "federation" / "identity.json"
        self.assertTrue(identity_file.is_file())
        log = FederationAuditLog.for_data_dir(self.data)
        self.assertTrue(log.verify()["ok"])
        rows = log.list()
        self.assertEqual(rows[0]["event"], "identity_initialized")
        # 审计库丢失后已有身份：identity 命令补记再放行。
        log.db_path.unlink()
        checkpoint, key = checkpoint_paths(log.db_path)
        checkpoint.unlink()
        key.unlink()
        proc = _run_cli("federation.py", "--data-dir", str(self.data),
                        "identity", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = FederationAuditLog.for_data_dir(self.data).list()
        self.assertEqual(len(rows), 1)
        self.assertIn("identity=backfilled", rows[0]["detail_preview"])

    def test_m1_audit_failure_no_identity_file(self):
        self.data.mkdir(parents=True)
        # 损坏检查点使 record fail-closed：身份不得落盘。
        (self.data / "federation_audit.checkpoint.json").write_text(
            "{broken", encoding="utf-8")
        (self.data / "federation_audit.checkpoint.key").write_bytes(
            hashlib.sha256(b"r4c-key").digest())
        proc = _run_cli("federation.py", "--data-dir", str(self.data),
                        "identity", "--init", "--json")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(
            (self.data / "federation" / "identity.json").exists())


class KnowledgeProvenanceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.kb = KnowledgeBase(Path(self._tmp.name) / "kb.sqlite3")

    def test_m3_source_type_groups_versions(self):
        manual = self.kb.add(
            title="同源", source="docs/x.md", content="内容 alpha",
            source_type="manual")
        document = self.kb.add(
            title="同源", source="docs/x.md", content="内容 alpha",
            source_type="document")
        self.assertNotEqual(manual, document)
        self.assertTrue(self.kb.get(manual)["is_current"])
        self.assertTrue(self.kb.get(document)["is_current"])
        v2 = self.kb.add(
            title="同源", source="docs/x.md", content="内容 beta",
            source_type="document")
        self.assertEqual(self.kb.get(v2)["version"], 2)
        self.assertTrue(self.kb.get(manual)["is_current"])
        self.assertEqual(
            [c["doc_id"] for c in self.kb.history(
                source="docs/x.md", source_type="document")],
            [document, v2])

    def test_m3_rollback_requires_fresh_fetched_at_or_flag(self):
        v1 = self.kb.add_document(
            title="规则", source_label="docs/r.md",
            content="第一版 gamma")
        # add_document 无 fetched_at 口径，用 add 精确控制时间。
        kb = KnowledgeBase(Path(self._tmp.name) / "kb2.sqlite3")
        a = kb.add(title="规则", source="docs/r.md",
                   content="第一版 gamma", source_type="document",
                   fetched_at="2026-01-01T00:00:00+00:00")
        b = kb.add(title="规则", source="docs/r.md",
                   content="第二版 delta", source_type="document",
                   fetched_at="2026-02-01T00:00:00+00:00")
        again = kb.add(title="规则", source="docs/r.md",
                       content="第一版 gamma",
                       source_type="document",
                       fetched_at="2026-01-15T00:00:00+00:00")
        self.assertEqual(again, a)
        self.assertTrue(kb.get(b)["is_current"])  # 旧抓取不回滚
        self.assertFalse(kb.get(a)["is_current"])
        kb.add(title="规则", source="docs/r.md",
               content="第一版 gamma", source_type="document",
               fetched_at="2026-01-15T00:00:00+00:00",
               allow_rollback=True)
        self.assertTrue(kb.get(a)["is_current"])
        self.assertIsNotNone(v1)

    def test_m3_legacy_unique_key_migration(self):
        path = Path(self._tmp.name) / "legacy.sqlite3"
        content = "旧库正文 epsilon"
        digest = hashlib.sha256(content.encode()).hexdigest()
        with closing(sqlite3.connect(path)) as db:
            db.execute("""
                CREATE TABLE knowledge_docs (
                    doc_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL, source TEXT NOT NULL,
                    source_type TEXT NOT NULL, content TEXT NOT NULL,
                    summary TEXT NOT NULL, content_hash TEXT NOT NULL,
                    fetched_at TEXT NOT NULL,
                    UNIQUE(source, content_hash))""")
            db.execute(
                "INSERT INTO knowledge_docs(title,source,source_type,"
                "content,summary,content_hash,fetched_at) "
                "VALUES (?,?,?,?,?,?,?)",
                ("旧", "docs/l.md", "document", content, content,
                 digest, "2026-12-01T00:00:00+00:00"))
            db.commit()
        kb = KnowledgeBase(path)
        manual = kb.add(title="旧", source="docs/l.md",
                        content=content, source_type="manual")
        self.assertNotEqual(manual, 1)
        self.assertTrue(kb.get(1)["is_current"])
        self.assertTrue(kb.get(manual)["is_current"])
        self.assertTrue(kb.get(1)["verified"])

    def test_m4_tamper_marked_unverified(self):
        doc = self.kb.add_document(
            title="审批", source_label="docs/a.md",
            content="审批门正文 zetaunique 必须批准")
        self.assertTrue(self.kb.get(doc)["verified"])
        hits = self.kb.search("zetaunique")
        self.assertTrue(hits[0].verified)
        with closing(sqlite3.connect(self.kb.db_path)) as db:
            db.execute(
                "UPDATE knowledge_docs SET title='伪造标题' "
                "WHERE doc_id=?", (doc,))
            db.commit()
        self.assertFalse(self.kb.get(doc)["verified"])
        hits = self.kb.search("zetaunique")
        self.assertFalse(hits[0].verified)
        self.assertIn("未验证", hits[0].citation(1))
        with closing(sqlite3.connect(self.kb.db_path)) as db:
            db.execute(
                "UPDATE knowledge_docs SET content='篡改正文' "
                "WHERE doc_id=?", (doc,))
            db.commit()
        self.assertFalse(self.kb.get(doc)["verified"])

    def test_history_pagination_current_always_included(self):
        ids = [self.kb.add_document(
            title="链", source_label="docs/c.md",
            content=f"版本内容 {i} etaunique") for i in range(3)]
        page = self.kb.history(doc_id=ids[0], limit=1, offset=0)
        self.assertEqual(page[0]["doc_id"], ids[0])
        self.assertIn(ids[-1], [c["doc_id"] for c in page])
        self.assertTrue(all(c["verified"] for c in page))

    def test_stats_recent_current_only_and_input_guards(self):
        self.kb.add_document(title="一", source_label="docs/s.md",
                             content="第一版 theta")
        v2 = self.kb.add_document(title="二", source_label="docs/s.md",
                                  content="第二版 iota")
        stats = knowledge_stats(Path(self._tmp.name))
        # stats 读 data_dir/knowledge.sqlite3，此处库名不同，
        # 改用同名库验证口径。
        data = Path(self._tmp.name) / "data"
        kb = KnowledgeBase(data / "knowledge.sqlite3")
        kb.add_document(title="一", source_label="docs/s.md",
                        content="第一版 theta")
        current = kb.add_document(
            title="二", source_label="docs/s.md", content="第二版 iota")
        stats = knowledge_stats(data)
        self.assertEqual([r["doc_id"] for r in stats["recent"]],
                         [current])
        self.assertIsNotNone(v2)
        with self.assertRaises(ValueError):
            self.kb.add(title="坏\n标题", source="docs/t.md",
                        content="正文")
        with self.assertRaises(ValueError):
            self.kb.add(title="长", source="docs/t.md",
                        content="x" * 100_001)


class EvalReadOnlyTests(unittest.TestCase):
    def test_m6_evaluation_does_not_purge_or_touch_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            kb = KnowledgeBase(base / "kb.sqlite3")
            doc = kb.add_document(
                title="审批", source_label="docs/a.md",
                content="审批门批准流程 kappaunique")
            memory = AgentMemoryStore(base / "m.sqlite3")
            fresh = memory.remember(
                "审批经验 kappaunique 新鲜", tags=["approval"],
                importance=0.9, now=NOW)
            expired = memory.remember(
                "审批经验 kappaunique 已过期", tags=["approval"],
                importance=0.9, ttl_days=1,
                now=NOW - timedelta(days=5))
            report = evaluate_retrieval(
                [{"query": "审批 kappaunique",
                  "relevant": [f"knowledge:{doc}",
                               f"memory:{fresh.memory_id}"]}],
                knowledge_base=kb, memory_store=memory, ks=(1, 5))
            self.assertIn("hybrid", report["modes"])
            with closing(sqlite3.connect(memory.path)) as db:
                rows = {r[0]: (r[1], r[2]) for r in db.execute(
                    "SELECT id, access_count, last_accessed_at "
                    "FROM agent_memories")}
            self.assertIn(expired.memory_id, rows)  # 未 purge
            self.assertEqual(rows[fresh.memory_id], (0, None))
            self.assertEqual(rows[expired.memory_id], (0, None))
            # 直接只读召回同样不刷计数、过期不召回。
            hits = memory.semantic_recall(
                "审批 kappaunique", read_only=True)
            self.assertNotIn(expired.memory_id,
                             [h.memory_id for h in hits])
            with closing(sqlite3.connect(memory.path)) as db:
                count = db.execute(
                    "SELECT SUM(access_count) FROM agent_memories"
                ).fetchone()[0]
            self.assertEqual(count, 0)

    def test_evalcase_direct_validation_and_ranking_cap(self):
        with self.assertRaises(ValueError):
            EvalCase(query="", relevant=(("a", 1.0),))
        with self.assertRaises(ValueError):
            EvalCase(query="q", relevant=(("a", float("nan")),))
        with self.assertRaises(ValueError):
            EvalCase(query="q",
                     relevant=(("a", 1.0), ("a", 2.0)))

        def flood():
            while True:
                yield "dup"

        self.assertEqual(
            recall_at_k(flood(), {"dup": 1.0}, 1), 1.0)

    def test_decay_bad_timestamp_and_preview_sanitize(self):
        with tempfile.TemporaryDirectory() as tmp:
            memory = AgentMemoryStore(Path(tmp) / "m.sqlite3")
            record = memory.remember(
                "坏时间戳经验\x1b[31m lambdaunique", importance=0.5,
                now=NOW - timedelta(days=10))
            with closing(sqlite3.connect(memory.path)) as db:
                db.execute(
                    "UPDATE agent_memories SET created_at='not-a-date',"
                    " access_count=-5 WHERE id=?",
                    (record.memory_id,))
                db.commit()
            report = memory.decay_report(now=NOW)
            self.assertFalse(report["truncated"])
            item = next(s for s in report["suggestions"]
                        if s["memory_id"] == record.memory_id)
            self.assertIn("bad_timestamp", item["reasons"])
            self.assertEqual(item["access_count"], 0)
            self.assertNotIn("\x1b", item["preview"])
            with self.assertRaises(ValueError):
                memory.decay_report(now="2026-12-26")
            with self.assertRaises(ValueError):
                memory.recall("x", now=12345)


class KnowledgeCliTests(unittest.TestCase):
    def test_m5_add_file_hardlink_and_oversize_rejected(self):
        if os.name == "nt":
            self.skipTest("hardlink 口径 Windows 条件跳过")
        src = ROOT / "tmp_r4c_addfile_src.md"
        link = ROOT / "tmp_r4c_addfile_link.md"
        big = ROOT / "tmp_r4c_addfile_big.md"
        for path in (src, link, big):
            path.unlink(missing_ok=True)
        try:
            src.write_text("# R4C 测试文档 muunique\n正文内容。\n",
                           encoding="utf-8")
            os.link(src, link)
            big.write_text("x" * (512 * 1024 + 1), encoding="utf-8")
            with tempfile.TemporaryDirectory() as tmp:
                data = str(Path(tmp) / "data")
                proc = _run_cli(
                    "knowledge.py", "--data-dir", data,
                    "add-file", link.name)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                proc = _run_cli(
                    "knowledge.py", "--data-dir", data,
                    "add-file", big.name)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                # 硬链接存在时源文件 st_nlink=2 同样拒绝；
                # 删链接后恢复单链接才可入库。
                proc = _run_cli(
                    "knowledge.py", "--data-dir", data,
                    "add-file", src.name)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                link.unlink()
                proc = _run_cli(
                    "knowledge.py", "--data-dir", data,
                    "add-file", src.name)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("已入库", proc.stdout)
        finally:
            for path in (src, link, big):
                path.unlink(missing_ok=True)

    def test_lazy_construction_sample_and_decay(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            proc = _run_cli("knowledge.py", "--data-dir", str(data),
                            "eval", "--sample", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((data / "knowledge.sqlite3").exists())
            proc = _run_cli("knowledge.py", "--data-dir", str(data),
                            "memory-decay", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((data / "knowledge.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
