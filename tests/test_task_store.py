import tempfile
import multiprocessing
import threading
import unittest
from unittest.mock import patch
from pathlib import Path

from xg_platform.task_store import TaskStore


def _create_tasks_in_process(path: str, count: int, worker: int) -> None:
    store = TaskStore(path)
    for index in range(count):
        store.create(f"worker-{worker}-task-{index}", created_by=f"worker-{worker}")


class TaskStoreTests(unittest.TestCase):
    def test_create_and_approve_run_complete(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TaskStore(Path(temp) / "state" / "tasks.json")
            task = store.create("建立项目骨架")
            self.assertEqual(task["state"], "pending")
            store.transition(task["id"], "approved", actor="user")
            store.transition(task["id"], "running", actor="commander")
            done = store.transition(task["id"], "completed", actor="commander", result="ok")
            self.assertEqual(done["state"], "completed")

    def test_blocks_invalid_transition(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TaskStore(Path(temp) / "tasks.json")
            task = store.create("测试")
            with self.assertRaises(ValueError):
                store.transition(task["id"], "completed")

    def test_concurrent_threads_and_store_instances_do_not_lose_tasks(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "tasks.json"
            stores = [TaskStore(path) for _ in range(8)]
            errors = []
            def worker(index):
                try:
                    for n in range(15):
                        stores[index].create(f"thread-{index}-{n}")
                except Exception as exc:
                    errors.append(exc)
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for thread in threads: thread.start()
            for thread in threads: thread.join(timeout=20)
            self.assertFalse(any(thread.is_alive() for thread in threads))
            self.assertEqual(errors, [])
            self.assertEqual(len(TaskStore(path).list_tasks()), 120)
            self.assertEqual(len(TaskStore(path).audit_events()), 120)

    def test_concurrent_processes_do_not_lose_tasks(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / "tasks.json")
            TaskStore(path)
            ctx = multiprocessing.get_context("spawn")
            processes = [ctx.Process(target=_create_tasks_in_process, args=(path, 12, i))
                         for i in range(4)]
            for process in processes: process.start()
            for process in processes: process.join(timeout=30)
            for process in processes:
                if process.is_alive():
                    process.terminate(); process.join()
                    self.fail("task store worker process timed out")
                self.assertEqual(process.exitcode, 0)
            self.assertEqual(len(TaskStore(path).list_tasks()), 48)
            self.assertEqual(len(TaskStore(path).audit_events()), 48)

    def test_windows_atomic_replace_retries_transient_access_denied(self):
        import os
        if os.name != "nt":
            self.skipTest("Windows-specific replace retry")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "tasks.json"
            store = TaskStore(path)
            real_replace = os.replace
            attempts = {"count": 0}
            def flaky_replace(source, destination):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    error = PermissionError(5, "Access is denied")
                    error.winerror = 5
                    raise error
                return real_replace(source, destination)
            with patch("xg_platform.task_store.os.replace", side_effect=flaky_replace), \
                 patch("xg_platform.task_store.time.sleep", return_value=None):
                task = store.create("retry atomic replace")
            self.assertEqual(task["state"], "pending")
            self.assertEqual(attempts["count"], 2)
            self.assertEqual(len(store.list_tasks()), 1)

    def test_snapshot_bytes_returns_validated_task_and_audit_state(self):
        import json
        with tempfile.TemporaryDirectory() as temp:
            store = TaskStore(Path(temp) / "tasks.json")
            store.create("snapshot fixture")
            snapshot = store.snapshot_bytes()
            decoded = json.loads(snapshot.decode("utf-8"))
            self.assertEqual(decoded["schema_version"], 1)
            self.assertEqual(len(decoded["tasks"]), 1)
            self.assertEqual(len(decoded["audit"]), 1)

    def test_missing_task_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            store = TaskStore(Path(temp) / "tasks.json")
            with self.assertRaises(KeyError):
                store.transition("missing", "blocked")


if __name__ == "__main__":
    unittest.main()
