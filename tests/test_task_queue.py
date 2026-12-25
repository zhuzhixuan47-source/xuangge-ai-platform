"""任务队列与异步执行测试（全离线、单步 tick、零成本）。"""
import importlib.util
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from xg_platform.agent_chat import build_chat_service
from xg_platform.observability import AlertStore
from xg_platform.task_queue import TaskQueue, collect_queue

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def _load_dashboard():
    spec = importlib.util.spec_from_file_location(
        "dashboard", ROOT / "tools" / "dashboard.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ok_runner(task):
    return {"status": "completed", "summary": f"完成 {task.title}",
            "output": "产出", "audit_id": "audit-1", "verdict": "PASS"}


class TaskQueueTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "data"
        self.data.mkdir(parents=True)
        self.db = self.data / "agent_state.sqlite3"
        self.queue = TaskQueue(self.db)

    def tearDown(self):
        self._tmp.cleanup()

    def test_submit_tick_done_and_result_query(self):
        task = self.queue.submit("查看项目结构", now=NOW)
        self.assertEqual(task.status, "queued")
        self.assertTrue(task.queue_id.startswith("q-"))
        outcome = self.queue.tick(_ok_runner, now=NOW)
        self.assertEqual(outcome.status, "done")
        self.assertEqual(outcome.queue_id, task.queue_id)
        done = self.queue.get(task.queue_id)
        self.assertEqual(done.status, "done")
        self.assertEqual(done.result_status, "completed")
        self.assertEqual(done.output, "产出")
        self.assertEqual(done.audit_id, "audit-1")
        self.assertEqual(done.attempts, 1)
        self.assertIsNotNone(done.finished_at)
        # 空队列 tick 返回 None，不常驻不报错。
        self.assertIsNone(self.queue.tick(_ok_runner, now=NOW))
        self.assertEqual(self.queue.counts()["done"], 1)

    def test_priority_order_then_fifo(self):
        low = self.queue.submit("低优先", priority=-5, now=NOW)
        first = self.queue.submit("同级先到", priority=10, now=NOW)
        second = self.queue.submit("同级后到", priority=10, now=NOW)
        mid = self.queue.submit("中优先", priority=0, now=NOW)
        order = [t.queue_id for t in self.queue.list_tasks(
            status="queued")]
        self.assertEqual(order, [first.queue_id, second.queue_id,
                                 mid.queue_id, low.queue_id])
        seen = []
        while True:
            outcome = self.queue.tick(
                lambda t: seen.append(t.queue_id) or _ok_runner(t),
                now=NOW)
            if outcome is None:
                break
        self.assertEqual(seen, order)

    def test_cancel_only_queued(self):
        task = self.queue.submit("取消我", now=NOW)
        cancelled = self.queue.cancel(task.queue_id, now=NOW)
        self.assertEqual(cancelled.status, "cancelled")
        self.assertIsNone(self.queue.tick(_ok_runner, now=NOW))
        with self.assertRaises(ValueError):
            self.queue.cancel(task.queue_id, now=NOW)
        with self.assertRaises(ValueError):
            self.queue.cancel("q-missing", now=NOW)
        running = self.queue.submit("执行中", now=NOW)
        claimed = self.queue.claim_next("w1", now=NOW)
        self.assertEqual(claimed.queue_id, running.queue_id)
        with self.assertRaises(ValueError):
            self.queue.cancel(running.queue_id, now=NOW)

    def test_concurrent_claim_never_duplicates(self):
        ids = [self.queue.submit(f"任务{i}", now=NOW).queue_id
               for i in range(12)]
        claimed, lock = [], threading.Lock()

        def worker(n):
            queue = TaskQueue(self.db)
            while True:
                task = queue.claim_next(f"w{n}", now=NOW)
                if task is None:
                    return
                with lock:
                    claimed.append(task.queue_id)

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(sorted(claimed), sorted(ids))
        self.assertEqual(len(claimed), len(set(claimed)))

    def test_failure_and_exception_raise_alert(self):
        bad = self.queue.submit("会失败", now=NOW)
        outcome = self.queue.tick(
            lambda t: {"status": "blocked_write",
                       "summary": "写意图拦截"}, now=NOW)
        self.assertEqual(outcome.status, "failed")
        self.assertTrue(outcome.alert_created)
        self.assertEqual(self.queue.get(bad.queue_id).status, "failed")
        boom = self.queue.submit("抛异常", now=NOW)

        def explode(task):
            raise RuntimeError("boom")

        outcome = self.queue.tick(explode, now=NOW)
        self.assertEqual(outcome.status, "failed")
        self.assertIn("RuntimeError", outcome.summary)
        alerts = AlertStore(self.db).list_alerts(
            unacknowledged_only=True)
        queue_alerts = [a for a in alerts if a["source"] == "queue"]
        self.assertEqual(len(queue_alerts), 2)
        self.assertTrue(any(bad.queue_id in a["message"]
                            for a in queue_alerts))
        self.assertTrue(any(boom.queue_id in a["message"]
                            for a in queue_alerts))

    def test_validation_idempotency_and_stale_recovery(self):
        with self.assertRaises(ValueError):
            self.queue.submit("  ", now=NOW)
        with self.assertRaises(ValueError):
            self.queue.submit("x", priority=101, now=NOW)
        with self.assertRaises(ValueError):
            self.queue.submit("x", priority=True, now=NOW)
        with self.assertRaises(ValueError):
            self.queue.submit("x" * 4001, now=NOW)
        one = self.queue.submit("幂等", idempotency_key="k1", now=NOW)
        two = self.queue.submit("幂等", idempotency_key="k1", now=NOW)
        self.assertEqual(one.queue_id, two.queue_id)
        self.assertEqual(self.queue.counts()["queued"], 1)
        claimed = self.queue.claim_next("w1", now=NOW)
        self.assertEqual(claimed.queue_id, one.queue_id)
        # 新鲜 running 不回收；超时才回收且不重放。
        self.assertEqual(self.queue.recover_stale(
            stale_after_seconds=3600,
            now=NOW + timedelta(minutes=30)), [])
        recovered = self.queue.recover_stale(
            stale_after_seconds=3600, now=NOW + timedelta(hours=2))
        self.assertEqual([t.queue_id for t in recovered],
                         [one.queue_id])
        task = self.queue.get(one.queue_id)
        self.assertEqual(task.status, "failed")
        self.assertEqual(task.result_status, "interrupted")
        self.assertIsNone(self.queue.tick(_ok_runner, now=NOW))

    def test_collect_queue_degrades(self):
        self.assertFalse(collect_queue(
            Path(self._tmp.name) / "missing")["available"])
        self.queue.submit("查看系统信息", now=NOW)
        data = collect_queue(self.data)
        self.assertTrue(data["available"])
        self.assertEqual(data["counts"]["queued"], 1)
        self.assertEqual(data["tasks"][0]["title"], "查看系统信息")


class QueueIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "data"
        self.service = build_chat_service(root=ROOT, data_dir=self.data)

    def tearDown(self):
        self._tmp.cleanup()

    def test_chat_queue_command_end_to_end(self):
        reply = self.service.handle_command("/queue submit 查看项目结构")
        self.assertIn("已入队", reply)
        listing = self.service.handle_command("/queue")
        self.assertIn("queued 1", listing)
        self.assertIn("查看项目结构", listing)
        outcome_text = self.service.handle_command("/queue tick")
        self.assertIn("done", outcome_text)
        counts = self.service.queue.counts()
        self.assertEqual(counts["done"], 1)
        task = self.service.queue.list_tasks()[0]
        status = self.service.handle_command(
            f"/queue status {task.queue_id}")
        self.assertIn("状态 done", status)
        self.assertIn("/queue", self.service.handle_command("/help"))

    def test_chat_queue_write_intent_blocked_and_alerts(self):
        self.service.handle_command("/queue submit 帮我修改文件 README.md")
        outcome = self.service.tick_queue()
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.result_status, "blocked_write")
        self.assertTrue(outcome.alert_created)
        alerts = AlertStore(self.data / "agent_state.sqlite3") \
            .list_alerts(unacknowledged_only=True)
        self.assertTrue(any(a["source"] == "queue" for a in alerts))

    def test_scheduler_tick_all_consumes_one_queue_task(self):
        self.service.queue.submit("查看系统信息", source="test")
        self.service.queue.submit("查看项目结构", source="test")
        result = self.service.tick_all()
        self.assertEqual(result["scheduled"], [])
        self.assertEqual(result["queue"].status, "done")
        self.assertEqual(self.service.queue.counts()["queued"], 1)

    def test_cli_submit_list_tick_status_cancel(self):
        def run(*args):
            return subprocess.run(
                [sys.executable, str(ROOT / "tools" / "queue.py"),
                 "--data-dir", str(self.data), *args],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120)

        submitted = run("submit", "查看项目结构", "--priority", "5")
        self.assertEqual(submitted.returncode, 0, submitted.stderr)
        self.assertIn("已入队", submitted.stdout)
        queue_id = self.service.queue.list_tasks()[0].queue_id
        listed = run("list", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        payload = json.loads(listed.stdout)
        self.assertEqual(payload["counts"]["queued"], 1)
        ticked = run("tick", "--once")
        self.assertEqual(ticked.returncode, 0, ticked.stderr)
        self.assertIn("done", ticked.stdout)
        status = run("status", queue_id)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("[done]", status.stdout)
        run("submit", "查看系统信息")
        second = [t for t in self.service.queue.list_tasks()
                  if t.status == "queued"][0]
        cancelled = run("cancel", second.queue_id)
        self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
        self.assertIn("已取消", cancelled.stdout)
        missing = run("status", "q-missing")
        self.assertEqual(missing.returncode, 1)

    def test_queue_cli_does_not_shadow_stdlib_queue(self):
        # tools/queue.py 与标准库同名：tools 在 sys.path 时
        # import queue / concurrent.futures 必须拿到标准库。
        code = ("import sys; sys.path.insert(0, r'%s'); "
                "import queue; assert hasattr(queue, 'SimpleQueue'); "
                "from concurrent.futures import ThreadPoolExecutor; "
                "print('shadow-ok')") % (ROOT / "tools")
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True,
            text=True, encoding="utf-8", errors="replace",
            timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("shadow-ok", proc.stdout)

    def test_dashboard_queue_section(self):
        self.service.queue.submit("查看项目结构", priority=3,
                                  source="test")
        dashboard = _load_dashboard()
        page = dashboard.render_html(
            dashboard.collect_dashboard(self.data))
        self.assertIn("任务队列 QUEUE", page)
        self.assertIn("查看项目结构", page)
        self.assertIn("queued 1", page)


if __name__ == "__main__":
    unittest.main()
