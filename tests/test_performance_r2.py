"""性能与可靠性 R2：索引、并发压力、故障注入（零成本）。

断言口径：索引存在且查询计划走索引（不依赖墙钟）、并发
追加审计链不分叉不丢行、故障（锁库/截断/进程被杀）下
fail-closed 且链可校验。不启动 Listener/SCM、不发真实请求。
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from xg_platform.agent_core import AgentMemoryStore  # noqa: E402
from xg_platform.federation import FederationAuditLog  # noqa: E402
from xg_platform.knowledge_base import KnowledgeBase  # noqa: E402
from xg_platform.observability import (  # noqa: E402
    AlertStore, chain_values, ensure_chain_columns, verify_chain)


def _index_names(db_path, table):
    with closing(sqlite3.connect(db_path)) as db:
        return {r[1] for r in db.execute(
            f"PRAGMA index_list({table})")}


def _plan(db_path, sql, params=()):
    with closing(sqlite3.connect(db_path)) as db:
        return " | ".join(
            str(r[-1]) for r in db.execute(
                f"EXPLAIN QUERY PLAN {sql}", params))


class IndexTests(unittest.TestCase):
    def test_memory_indexes_exist_and_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mem.sqlite3"
            store = AgentMemoryStore(path)
            for i in range(30):
                store.remember(f"记忆内容 {i} 平台", namespace="shared")
            names = _index_names(path, "agent_memories")
            self.assertIn("idx_agent_memories_ns_created", names)
            self.assertIn("idx_agent_memories_expires", names)
            plan = _plan(
                path,
                "SELECT * FROM agent_memories WHERE namespace=? "
                "ORDER BY created_at DESC LIMIT 2000", ("shared",))
            self.assertIn("idx_agent_memories_ns_created", plan)
            plan = _plan(
                path,
                "DELETE FROM agent_memories WHERE expires_at "
                "IS NOT NULL AND expires_at <= ?", ("2999-01-01",))
            self.assertIn("idx_agent_memories_expires", plan)

    def test_knowledge_current_recent_index_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "kb.sqlite3"
            kb = KnowledgeBase(path)
            for i in range(10):
                kb.add(title=f"文档{i}", source=f"doc-{i}",
                       content=f"平台知识内容 {i}")
            self.assertIn("idx_knowledge_current_recent",
                          _index_names(path, "knowledge_docs"))
            plan = _plan(
                path,
                "SELECT doc_id FROM knowledge_docs "
                "WHERE is_current=1 ORDER BY fetched_at DESC, "
                "doc_id DESC LIMIT 5")
            self.assertIn("idx_knowledge_current_recent", plan)

    def test_alert_indexes_exist_and_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.sqlite3"
            store = AlertStore(path)
            store.raise_alert(source="test", severity="warning",
                              category="perf", message="告警一")
            names = _index_names(path, "platform_alerts")
            self.assertIn("idx_platform_alerts_unacked", names)
            self.assertIn("idx_platform_alerts_dedupe", names)
            plan = _plan(
                path,
                "SELECT * FROM platform_alerts WHERE "
                "acknowledged=0 ORDER BY last_at DESC LIMIT 20")
            self.assertIn("idx_platform_alerts_unacked", plan)
            plan = _plan(
                path,
                "SELECT alert_id FROM platform_alerts WHERE "
                "dedupe_key=? AND acknowledged=0", ("k",))
            self.assertIn("idx_platform_alerts_dedupe", plan)

    def test_chain_null_partial_index_and_append_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute(
                    "CREATE TABLE t_audit (audit_id TEXT, at TEXT)")
                ensure_chain_columns(db, "t_audit",
                                     ("audit_id", "at"))
                db.commit()
                for i in range(50):
                    seq, prev, digest = chain_values(
                        db, "t_audit",
                        {"audit_id": f"a{i}", "at": "2026-01-01"})
                    db.execute(
                        "INSERT INTO t_audit VALUES (?,?,?,?,?)",
                        (f"a{i}", "2026-01-01", seq, prev, digest))
                db.commit()
                result = verify_chain(db, "t_audit",
                                      ("audit_id", "at"))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["rows"], 50)
            self.assertIn("idx_t_audit_chain_null",
                          _index_names(path, "t_audit"))
            plan = _plan(
                path,
                "SELECT COUNT(*) FROM t_audit WHERE chain_seq "
                "IS NULL OR prev_hash IS NULL OR row_hash IS NULL")
            self.assertIn("idx_t_audit_chain_null", plan)
            plan = _plan(path,
                         "SELECT MAX(chain_seq) FROM t_audit")
            self.assertIn("idx_t_audit_chain_seq_unique", plan)

    def test_chain_append_rejects_null_row_after_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "audit.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                db.execute(
                    "CREATE TABLE t_audit (audit_id TEXT, at TEXT)")
                ensure_chain_columns(db, "t_audit",
                                     ("audit_id", "at"))
                db.execute(
                    "INSERT INTO t_audit(audit_id, at) "
                    "VALUES ('x', '2026-01-01')")
                db.commit()
                with self.assertRaises(ValueError):
                    chain_values(db, "t_audit",
                                 {"audit_id": "y", "at": "2026-01-01"})


class ConcurrencyStressTests(unittest.TestCase):
    def test_federation_audit_concurrent_record_no_fork(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = FederationAuditLog(Path(tmp) / "federation_audit.sqlite3")
            errors = []

            def worker(n):
                try:
                    for i in range(15):
                        log.record(
                            "share_evaluated", decision="denied",
                            detail=f"reason_code=worker{n}_{i}")
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(n,))
                       for n in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(60)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual(errors, [])
            result = log.verify()
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["rows"], 90)
            seqs = [r["chain_seq"] for r in log.list(limit=200)]
            self.assertEqual(sorted(seqs), list(range(1, 91)))

    def test_memory_knowledge_mixed_concurrent_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AgentMemoryStore(Path(tmp) / "mem.sqlite3")
            kb = KnowledgeBase(Path(tmp) / "kb.sqlite3")
            errors = []

            def worker(n):
                try:
                    for i in range(20):
                        store.remember(f"线程{n} 记忆 {i} 平台巡检")
                        store.recall("平台巡检", limit=3)
                        kb.add(title=f"t{n}-{i}", source=f"s{n}-{i}",
                               content=f"知识 {n} {i} 平台")
                        kb.search("平台", limit=3)
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(n,))
                       for n in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(90)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual(errors, [])
            self.assertEqual(kb.current_count(), 80)


class FaultInjectionTests(unittest.TestCase):
    def test_locked_database_writer_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mem.sqlite3"
            store = AgentMemoryStore(path)
            store.remember("初始记忆 平台")
            holder = sqlite3.connect(path, isolation_level=None)
            try:
                holder.execute("BEGIN IMMEDIATE")
                holder.execute(
                    "INSERT INTO agent_memories(id,content,tags_json,"
                    "importance,source,created_at,namespace) VALUES "
                    "('lock','x','[]',0.5,'t','2026-01-01','shared')")
                # 写锁被占：短超时连接写入应报错而非静默损坏
                with closing(sqlite3.connect(path, timeout=0.2)) as db:
                    with self.assertRaises(sqlite3.OperationalError):
                        db.execute(
                            "INSERT INTO agent_memories(id,content,"
                            "tags_json,importance,source,created_at,"
                            "namespace) VALUES ('y','x','[]',0.5,'t',"
                            "'2026-01-01','shared')")
                        db.commit()
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            # 锁释放后恢复正常
            store.remember("恢复记忆 平台")
            self.assertTrue(store.recall("恢复记忆"))

    def test_truncated_audit_db_verify_reports_not_crash(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "federation_audit.sqlite3"
            log = FederationAuditLog(path)
            log.record("share_evaluated", decision="denied",
                       detail="reason_code=x")
            data = path.read_bytes()
            path.write_bytes(data[: len(data) // 3])
            result = log.verify()
            self.assertFalse(result["ok"])

    def test_killed_process_mid_append_chain_still_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "federation_audit.sqlite3"
            script = (
                "import sys; sys.path.insert(0, %r)\n"
                "from xg_platform.federation import FederationAuditLog\n"
                "log = FederationAuditLog(%r)\n"
                "for i in range(100000):\n"
                "    log.record('share_evaluated', decision='denied',"
                " detail=f'reason_code=k{i}')\n"
                % (str(ROOT / "src"), str(db_path)))
            proc = subprocess.Popen(
                [sys.executable, "-c", script],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                # 等首行真正落盘再杀：全量负载下子进程启动慢，
                # 只看文件存在会在 rows=0 时误杀（时序假失败）。
                deadline = time.time() + 60
                while time.time() < deadline:
                    if db_path.is_file():
                        try:
                            with closing(sqlite3.connect(
                                    f"file:{db_path}?mode=ro",
                                    uri=True)) as db:
                                count = db.execute(
                                    "SELECT COUNT(*) FROM "
                                    "federation_audit").fetchone()[0]
                            if count > 0:
                                break
                        except sqlite3.Error:
                            pass
                    time.sleep(0.05)
                time.sleep(0.5)
            finally:
                proc.kill()
                proc.wait(timeout=30)
            # 被杀后：链本身完整（事务原子），检查点至多落后
            # 一行——verify 或 ok，或仅报检查点不一致，不报
            # 链序号/哈希损坏。
            result = FederationAuditLog(db_path).verify()
            chain_issues = [
                i for i in result["issues"]
                if "序号" in i or "row_hash" in i
                or "prev_hash" in i or "NULL" in i]
            self.assertEqual(chain_issues, [], result)
            self.assertGreater(result["rows"], 0)


if __name__ == "__main__":
    unittest.main()
