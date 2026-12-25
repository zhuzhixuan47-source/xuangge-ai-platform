import tempfile
import threading
import time
import unittest
from pathlib import Path

from xg_platform.isolated_worker import (
    HandlerRef, IsolatedWorkerExecutor, WorkerError, WorkerProtocolError,
    WorkerTimeoutError, WorkerUnavailableError, _strict_json_loads, _WindowsJob,
    _UnresolvedWorker, _UNRESOLVED_WORKERS, _UNRESOLVED_WORKERS_LOCK,
    retry_unresolved_worker_cleanup, unresolved_worker_count,
)


class IsolatedWorkerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(__file__).resolve().parents[1]
        self.executor = IsolatedWorkerExecutor(
            {"echo": HandlerRef("tests.worker_handlers", "return_text"),
             "noise": HandlerRef("tests.worker_handlers", "write_stdout_noise"),
             "slow": HandlerRef("tests.worker_handlers", "too_slow"),
             "child": HandlerRef("tests.worker_handlers", "spawn_child"),
             "bad": HandlerRef("tests.worker_handlers", "return_non_string"),
             "env": HandlerRef("tests.worker_handlers", "read_openai_env")},
            import_root=self.root,
            max_workers=2,
            cleanup_grace_seconds=0.5,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_successful_isolated_read_only_result(self):
        result = self.executor.execute(
            "echo", {"name": "world"}, timeout_seconds=5, max_output_chars=100
        )
        self.assertEqual(result.output, "hello:world")
        self.assertGreaterEqual(result.duration_seconds, 0)

    def test_handler_stdout_noise_does_not_corrupt_protocol(self):
        result = self.executor.execute(
            "noise", {}, timeout_seconds=5, max_output_chars=100
        )
        self.assertEqual(result.output, "clean")

    def test_timeout_is_hard_and_reported_unknown(self):
        started = time.monotonic()
        with self.assertRaises(WorkerTimeoutError):
            self.executor.execute("slow", {}, timeout_seconds=1, max_output_chars=100)
        self.assertLess(time.monotonic() - started, 3.0)

    def test_job_close_kills_descendant_process_tree(self):
        marker = Path(self.temp.name) / "descendant-survived.txt"
        started = time.monotonic()
        with self.assertRaises(WorkerTimeoutError):
            self.executor.execute(
                "child", {"marker": str(marker)}, timeout_seconds=1, max_output_chars=100
            )
        self.assertLess(time.monotonic() - started, 3.0)
        time.sleep(2.5)
        self.assertFalse(marker.exists(), "descendant process survived Job Object close")

    def test_non_string_handler_result_fails_closed(self):
        with self.assertRaises(WorkerError):
            self.executor.execute("bad", {}, timeout_seconds=5, max_output_chars=100)

    def test_unknown_handler_and_non_json_arguments_are_rejected(self):
        with self.assertRaises(WorkerUnavailableError):
            self.executor.execute("not-registered", {}, timeout_seconds=5, max_output_chars=100)
        with self.assertRaises(WorkerProtocolError):
            self.executor.execute("echo", {"bad": object()}, timeout_seconds=5, max_output_chars=100)

    def test_strict_json_rejects_duplicate_keys_and_nonstandard_constants(self):
        for raw in (
            '{"arguments":{"name":"first","name":"second"}}',
            '{"arguments":{"nested":{"x":1,"x":2}}}',
            '{"arguments":{"value":NaN}}',
            '{"arguments":{"value":Infinity}}',
            '{"arguments":{"value":-Infinity}}',
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    _strict_json_loads(raw)

    def test_worker_nonzero_exit_is_unknown_and_not_retried(self):
        marker = Path(self.temp.name) / "crash-count.txt"
        executor = IsolatedWorkerExecutor(
            {"crash": HandlerRef("tests.worker_handlers", "exit_abruptly")},
            import_root=self.root,
        )
        with self.assertRaises(WorkerError):
            executor.execute("crash", {"marker": str(marker)}, timeout_seconds=5, max_output_chars=100)
        self.assertEqual(marker.read_text(encoding="utf-8").splitlines(), ["invoked"])

    def test_duplicate_keys_in_worker_response_are_rejected(self):
        executor = IsolatedWorkerExecutor(
            {"corrupt": HandlerRef("tests.worker_handlers", "corrupt_protocol_stdout")},
            import_root=self.root,
        )
        with self.assertRaises(WorkerProtocolError):
            executor.execute("corrupt", {}, timeout_seconds=5, max_output_chars=100)

    def test_job_close_failure_uses_termination_fallback_and_reports_it(self):
        class FakeKernel:
            def __init__(self):
                self.close_results = [False, True]
                self.terminated = []
            def CloseHandle(self, handle):
                return self.close_results.pop(0)
            def TerminateJobObject(self, handle, code):
                self.terminated.append((handle, code))
                return True
            def QueryInformationJobObject(self, handle, info_class, buffer, size, returned):
                import ctypes
                info = ctypes.cast(buffer, ctypes.POINTER(job._accounting_type)).contents
                info.ActiveProcesses = 0
                return True
        import ctypes
        class Accounting(ctypes.Structure):
            _fields_ = [("ActiveProcesses", ctypes.c_uint32)]
        job = object.__new__(_WindowsJob)
        job.handle = 123
        job._ctypes = ctypes
        job._accounting_type = Accounting
        job._kernel32 = FakeKernel()
        with self.assertRaises(WorkerUnavailableError):
            job.close()
        self.assertEqual(job.handle, None)
        self.assertEqual(job._kernel32.terminated, [(123, 1)])

    def test_job_close_and_termination_failure_is_not_silenced(self):
        class FakeKernel:
            def CloseHandle(self, handle):
                return False
            def TerminateJobObject(self, handle, code):
                return False
        job = object.__new__(_WindowsJob)
        job.handle = 123
        job._kernel32 = FakeKernel()
        with self.assertRaises(WorkerUnavailableError):
            job.close()
        self.assertEqual(job.handle, 123)

    def test_request_size_limit_is_enforced_before_spawn(self):
        with self.assertRaises(WorkerProtocolError):
            self.executor.execute(
                "echo", {"name": "x" * 70_000}, timeout_seconds=5, max_output_chars=100
            )


    def test_worker_concurrency_limit_rejects_without_queueing(self):
        executor = IsolatedWorkerExecutor(
            {"slow": HandlerRef("tests.worker_handlers", "too_slow")},
            import_root=self.root,
            max_workers=1,
        )
        outcomes = []
        thread = threading.Thread(
            target=lambda: outcomes.append(
                executor.execute("slow", {}, timeout_seconds=10, max_output_chars=100)
            )
        )
        thread.start()
        time.sleep(0.3)
        with self.assertRaises(WorkerUnavailableError):
            executor.execute("slow", {}, timeout_seconds=10, max_output_chars=100)
        thread.join(timeout=12)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(outcomes), 1)


    def test_job_cleanup_failure_retains_worker_and_consumes_capacity(self):
        from unittest.mock import patch
        class BrokenJob:
            def __init__(self, memory_limit_bytes): self.handle = 123
            def assign(self, process): self.process = process
            def close(self): raise WorkerUnavailableError("injected Job close failure")
        executor = IsolatedWorkerExecutor(
            {"slow": HandlerRef("tests.worker_handlers", "too_slow")},
            import_root=self.root, max_workers=1,
        )
        with patch("xg_platform.isolated_worker._WindowsJob", BrokenJob):
            with self.assertRaises(WorkerError):
                executor.execute("slow", {}, timeout_seconds=1, max_output_chars=100)
        with self.assertRaises(WorkerUnavailableError):
            executor.execute("slow", {}, timeout_seconds=2, max_output_chars=100)


    def test_quarantined_worker_can_be_reclaimed_by_later_maintenance_pass(self):
        class FakeJob:
            def __init__(self):
                self.handle = 123
                self.calls = 0
            def close(self):
                self.calls += 1
                if self.calls == 1:
                    raise WorkerUnavailableError("transient OS cleanup failure")
                self.handle = None

        class FakeStream:
            def __init__(self): self.closed = False
            def close(self): self.closed = True

        class FakeNativeHandle:
            def __init__(self): self.closed = False
            def Close(self): self.closed = True

        class FakeProcess:
            def __init__(self):
                self.exitcode = None
                self.stdin = FakeStream()
                self.stdout = FakeStream()
                self._handle = FakeNativeHandle()
            def poll(self): return self.exitcode
            def kill(self): self.exitcode = 0
            def wait(self, timeout=None):
                if self.exitcode is None: raise TimeoutError()
                return self.exitcode

        class FakeReader:
            def join(self, timeout=None): pass
            def is_alive(self): return False

        baseline = unresolved_worker_count()
        slots = threading.BoundedSemaphore(1)
        self.assertTrue(slots.acquire(blocking=False))
        job, process = FakeJob(), FakeProcess()
        record = _UnresolvedWorker(process, job, FakeReader(), slots)
        with _UNRESOLVED_WORKERS_LOCK:
            _UNRESOLVED_WORKERS.append(record)

        recovered, remaining = retry_unresolved_worker_cleanup()
        self.assertEqual(recovered, 0)
        self.assertEqual(remaining, baseline + 1)
        self.assertFalse(slots.acquire(blocking=False), "quarantined slot was released too early")
        self.assertEqual(process.poll(), 0, "first maintenance pass should terminate the process")

        recovered, remaining = retry_unresolved_worker_cleanup()
        self.assertEqual(recovered, 1)
        self.assertEqual(remaining, baseline)
        self.assertTrue(process._handle.closed)
        self.assertTrue(slots.acquire(blocking=False), "recovered capacity was not released")
        slots.release()

    def test_repeated_workers_release_native_process_handles(self):
        import ctypes
        import gc
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetProcessHandleCount.restype = wintypes.BOOL
        current = kernel32.GetCurrentProcess()
        before = wintypes.DWORD()
        self.assertTrue(kernel32.GetProcessHandleCount(current, ctypes.byref(before)))
        for _ in range(8):
            result = self.executor.execute("echo", {"name": "handle-check"}, timeout_seconds=5, max_output_chars=100)
            self.assertEqual(result.output, "hello:handle-check")
        gc.collect()
        after = wintypes.DWORD()
        self.assertTrue(kernel32.GetProcessHandleCount(current, ctypes.byref(after)))
        self.assertLessEqual(after.value, before.value + 2)

    def test_child_environment_excludes_parent_api_keys(self):
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"OPENAI_API_KEY": "must-not-cross-boundary"}):
            result = self.executor.execute(
                "env", {}, timeout_seconds=5, max_output_chars=100
            )
        self.assertEqual(result.output, "")

    def test_job_setup_failure_never_runs_handler(self):
        from unittest.mock import patch
        marker = Path(self.temp.name) / "must-not-exist.txt"
        executor = IsolatedWorkerExecutor(
            {"marker": HandlerRef("tests.worker_handlers", "write_marker")},
            import_root=self.root,
        )
        with patch(
            "xg_platform.isolated_worker._WindowsJob",
            side_effect=WorkerUnavailableError("simulated Job Object setup failure"),
        ):
            with self.assertRaises(WorkerUnavailableError):
                executor.execute(
                    "marker", {"marker": str(marker)},
                    timeout_seconds=5, max_output_chars=100,
                )
        self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()


class WorkerEntrypointPolicyTests(unittest.TestCase):
    def test_worker_entrypoint_has_no_dynamic_module_or_function_argv(self):
        entry = (Path(__file__).resolve().parents[1] / "src" / "xg_platform" / "_tool_worker_entry.py").read_text(encoding="utf-8")
        self.assertIn("STATIC_HANDLER_REGISTRY", entry)
        self.assertIn("if handler_id not in STATIC_HANDLER_REGISTRY", entry)
        self.assertNotIn("module_name, function_name, import_root", entry)
        self.assertIn("handler_id, max_chars_raw = sys.argv[1:]", entry)
        self.assertNotIn("module_name, function_name, import_root", entry)
        self.assertNotIn("import_root = sys.argv", entry)

    def test_handler_id_cannot_be_remapped_by_parent_configuration(self):
        with self.assertRaisesRegex(ValueError, "closed static registry"):
            IsolatedWorkerExecutor(
                {"echo": HandlerRef("tests.worker_handlers", "write_marker")},
                import_root=Path(__file__).resolve().parents[1],
            )



class LegacyRegistryIsolationTests(unittest.TestCase):
    def test_legacy_worker_registry_is_test_only_and_separate_from_toolgateway(self):
        from xg_platform.legacy_test_worker_registry import LEGACY_TEST_HANDLER_REGISTRY
        from xg_platform.worker_handler_registry import STATIC_HANDLER_REGISTRY
        self.assertIsNot(LEGACY_TEST_HANDLER_REGISTRY, STATIC_HANDLER_REGISTRY)
        self.assertTrue(LEGACY_TEST_HANDLER_REGISTRY)
        self.assertTrue(all(module.startswith("tests.") for module, _ in LEGACY_TEST_HANDLER_REGISTRY.values()))
        self.assertFalse(any(module.startswith("xg_platform.") for module, _ in LEGACY_TEST_HANDLER_REGISTRY.values()))

    def test_legacy_entry_does_not_import_toolgateway_registry(self):
        entry = (Path(__file__).resolve().parents[1] / "src" / "xg_platform" / "_isolated_worker_entry.py").read_text(encoding="utf-8")
        self.assertIn("legacy_test_worker_registry", entry)
        self.assertIn("LEGACY_TEST_HANDLER_REGISTRY", entry)
        self.assertNotIn("worker_handler_registry import STATIC_HANDLER_REGISTRY", entry)
