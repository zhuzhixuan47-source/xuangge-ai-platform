"""性能与可靠性回归（PERFORMANCE_R1）。

- GuardianLedger 并发打开竞态：初始化曾在 autocommit 下逐条 DDL，
  DROP+CREATE TRIGGER 并发时报 "trigger already exists"，是已知
  flaky test_mult_process_capacity_race 的根因（容量本身从未超限）。
  初始化改为单个 BEGIN IMMEDIATE 事务后，新库首开与既有库重开
  都必须在多进程同时打开时全部成功。
- NLU 模糊纠正快速判定与旧算法（共享门槛 + 编辑距离）等价对拍。
- route_task 只做一次归一（曾内层算完不保存、外层重算）。
- 并发混合负载长稳（有界迭代）与资源泄漏检查（fd/线程/文件句柄）。
"""
from __future__ import annotations

import gc
import multiprocessing
import os
import random
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from xg_platform import agent_chat
from xg_platform.agent_chat import route_task
from xg_platform.agent_core import AgentMemoryStore
from xg_platform.guardian_ledger import GuardianLedger
from xg_platform.knowledge_base import KnowledgeBase
from xg_platform.nlu import _FUZZY_KEYWORDS, _fuzzy_fix_segment, edit_distance
from xg_platform.task_queue import TaskQueue

ARGS = "1" * 64
POLICY = "2" * 64


def _open_and_prepare(path, request_id, queue, barrier):
    try:
        barrier.wait(timeout=60)
        ledger = GuardianLedger(path, max_active_requests=3)
        _, created = ledger.prepare(
            request_id=request_id, handler_id="echo", gateway_pid=4000,
            gateway_sid="S-1-5-80-111-222-333-444-555",
            arguments_sha256=ARGS, policy_fingerprint=POLICY)
        queue.put(("ok", created))
    except Exception as exc:  # noqa: BLE001 - outcome reported to parent
        queue.put(("error", type(exc).__name__, str(exc)))


def _legacy_fuzzy_fix_segment(segment):
    """旧实现原样复制，作为等价性对拍的 oracle。"""
    fixes = []
    result = segment
    for keyword in _FUZZY_KEYWORDS:
        if keyword in result:
            continue
        size = len(keyword)
        for start in range(0, len(result) - size + 1):
            window = result[start:start + size]
            if window == keyword:
                continue
            shared = sum(1 for x, y in zip(window, keyword) if x == y)
            if shared < (size + 1) // 2:
                continue
            if edit_distance(window, keyword, limit=1) == 1:
                result = result[:start] + keyword + result[start + size:]
                fixes.append(f"{window}→{keyword}")
                break
    return result, fixes


class LedgerConcurrentOpenTests(unittest.TestCase):
    def _race(self, path: Path, workers: int = 10):
        ctx = multiprocessing.get_context("spawn" if os.name == "nt" else "fork")
        queue = ctx.Queue()
        barrier = ctx.Barrier(workers)
        processes = [
            ctx.Process(target=_open_and_prepare,
                        args=(str(path), f"{i:032x}", queue, barrier))
            for i in range(workers)]
        for proc in processes:
            proc.start()
        outcomes = [queue.get(timeout=60) for _ in processes]
        for proc in processes:
            proc.join(30)
        self.assertTrue(all(p.exitcode == 0 for p in processes),
                        [p.exitcode for p in processes])
        return outcomes

    def test_concurrent_first_open_of_fresh_ledger(self):
        # 新库首开：建表/ALTER/插入 schema 标记曾全部竞态。
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guardian.sqlite3"
            outcomes = self._race(path)
            self.assertEqual(
                sum(1 for x in outcomes if x[0] == "ok"), 3, outcomes)
            self.assertEqual(
                sum(1 for x in outcomes
                    if x[0] == "error" and x[1] == "CapacityExceeded"),
                7, outcomes)
            self.assertEqual(
                GuardianLedger(path, max_active_requests=3).active_count(), 3)

    def test_concurrent_reopen_of_existing_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guardian.sqlite3"
            GuardianLedger(path, max_active_requests=3)
            outcomes = self._race(path)
            self.assertEqual(
                sum(1 for x in outcomes if x[0] == "ok"), 3, outcomes)
            self.assertEqual(
                sum(1 for x in outcomes
                    if x[0] == "error" and x[1] == "CapacityExceeded"),
                7, outcomes)


class FuzzyEquivalenceTests(unittest.TestCase):
    def test_fast_fuzzy_matches_legacy_on_random_text(self):
        rng = random.Random(20261226)
        alphabet = "项目结构巡检系统信息生成报告知识库审计日志数据质量查看文件任务队列自动化智能体 git状态x"
        cases = ["", "查看项目结构", "项木结够", "目项结构", "知识苦",
                 "识知库", "git状太", "统系信息", "自动化", "动自化"]
        for _ in range(400):
            length = rng.randint(0, 24)
            cases.append("".join(rng.choice(alphabet)
                                 for _ in range(length)))
        # 关键词单字替换/转置变体，覆盖距离恰为 1 的边界。
        for keyword in _FUZZY_KEYWORDS:
            for i in range(len(keyword)):
                cases.append(keyword[:i] + "错" + keyword[i + 1:])
                if i + 1 < len(keyword):
                    cases.append(keyword[:i] + keyword[i + 1]
                                 + keyword[i] + keyword[i + 2:])
            cases.append("帮我" + keyword + "一下")
            cases.append("帮我" + keyword[:-1] + "错一下")
        for text in cases:
            self.assertEqual(_fuzzy_fix_segment(text),
                             _legacy_fuzzy_fix_segment(text), text)


class RouteTaskSingleNormalizeTests(unittest.TestCase):
    def test_normalize_runs_exactly_once(self):
        real = agent_chat.normalize_text
        with mock.patch.object(agent_chat, "normalize_text",
                               wraps=real) as spy:
            routed = route_task("帮我瞅瞅项木结够咋样")
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(routed.normalized_goal, "查看项目结构怎么样")
        self.assertTrue(routed.nlu_notes)

    def test_code_payload_not_normalized(self):
        routed = route_task("运行代码：print('瞅瞅')")
        self.assertEqual(routed.normalized_goal, "运行代码：print('瞅瞅')")
        self.assertEqual(routed.nlu_notes, ())


class MixedLoadSoakTests(unittest.TestCase):
    def test_concurrent_mixed_load_exact_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            memory = AgentMemoryStore(base / "memory.sqlite3")
            kb = KnowledgeBase(base / "knowledge.sqlite3")
            kb.add(title="管道校验", source="docs/a.md",
                   content="管道身份校验与审计哈希链", source_type="document")
            queue = TaskQueue(base / "state.sqlite3")
            errors: list[BaseException] = []
            workers, rounds = 6, 25

            def work(worker_id: int) -> None:
                try:
                    for i in range(rounds):
                        memory.remember(
                            f"经验 {worker_id}-{i} 管道校验",
                            tags=["soak"])
                        assert memory.recall("管道校验")
                        assert kb.semantic_search("管道校验")
                        queue.submit(f"查看项目结构 {worker_id}-{i}",
                                     title=f"soak-{worker_id}-{i}")
                        assert route_task("巡检一下").tool_id
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=work, args=(i,))
                       for i in range(workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual(errors, [])
            self.assertEqual(memory.count(), workers * rounds)
            self.assertEqual(queue.counts()["queued"],
                             workers * rounds)

    def test_repeated_operations_do_not_leak_handles(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            memory = AgentMemoryStore(base / "memory.sqlite3")
            kb = KnowledgeBase(base / "knowledge.sqlite3")
            kb.add(title="审计", source="docs/a.md",
                   content="审计哈希链校验", source_type="document")
            queue = TaskQueue(base / "state.sqlite3")
            ledger_path = base / "guardian.sqlite3"
            GuardianLedger(ledger_path, max_active_requests=3)

            def exercise(rounds: int) -> None:
                for i in range(rounds):
                    memory.remember(f"记忆 {i}", tags=["leak"])
                    memory.recall("记忆")
                    kb.semantic_search("审计")
                    queue.submit(f"任务 {i}", title=f"leak-{i}")
                    GuardianLedger(ledger_path, max_active_requests=3)
                    route_task("查看系统信息")

            exercise(5)  # 预热：连接池/缓存等一次性分配不计入泄漏
            gc.collect()
            fd_dir = Path("/proc/self/fd")
            fds_before = len(list(fd_dir.iterdir())) \
                if fd_dir.is_dir() else None
            threads_before = threading.active_count()
            exercise(60)
            gc.collect()
            if fds_before is not None:
                fds_after = len(list(fd_dir.iterdir()))
                self.assertLessEqual(fds_after, fds_before + 2,
                                     (fds_before, fds_after))
            self.assertLessEqual(threading.active_count(),
                                 threads_before + 1)
            # Windows 上若连接句柄泄漏，删除/改名会失败——跨平台泄漏探针。
            for name in ("memory.sqlite3", "knowledge.sqlite3",
                         "state.sqlite3", "guardian.sqlite3"):
                target = base / name
                if target.exists():
                    os.replace(target, base / (name + ".moved"))


if __name__ == "__main__":
    unittest.main()
