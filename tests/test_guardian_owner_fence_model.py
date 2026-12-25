"""Deterministic FAKE model for H2-C-04A-r2.

No Windows Mutex, TPM, SQLite, SCM, or Win32 APIs are called.
"""
from __future__ import annotations

import queue
import threading
import unittest
from dataclasses import dataclass


class FenceError(RuntimeError):
    pass


@dataclass(frozen=True)
class ProcessRecord:
    pid: int
    creation_time: int
    instance_id: str
    alive: bool = True


@dataclass
class FakeLease:
    owner_id: str
    owner_generation: int
    pid: int
    creation_time: int
    guardian_instance_id: str
    owner_thread_id: int
    owner_instance_id: str
    active: bool = True


class FakeTpmNvCounter:
    """Independent, non-rollbackable-in-model monotonic anchor."""

    def __init__(self, value: int = 0, identity: str = "fake-tpm-index-v1") -> None:
        self.provisioned = True
        self.value = value
        self.identity = identity
        self.increment_available = True
        self.read_available = True

    def read(self) -> tuple[str, int]:
        if not self.provisioned or not self.read_available:
            raise FenceError("TPM anchor unavailable or missing")
        return self.identity, self.value

    def increment(self) -> None:
        """Model TPM2_NV_Increment: success has no counter-value return."""
        if not self.provisioned or not self.increment_available:
            raise FenceError("TPM increment unavailable")
        self.value += 1


class FakeProcessInstanceObserver:
    """Queries a process table; callers cannot assert that an owner exited."""

    def __init__(self) -> None:
        self.processes: dict[int, ProcessRecord] = {}
        self.access_denied: set[int] = set()
        self.query_failure: set[int] = set()

    def register(self, record: ProcessRecord) -> None:
        self.processes[record.pid] = record

    def terminate(self, pid: int) -> None:
        old = self.processes.get(pid)
        if old is not None:
            self.processes[pid] = ProcessRecord(old.pid, old.creation_time,
                                                old.instance_id, False)

    def query_prior(self, *, pid: int, creation_time: int,
                    instance_id: str) -> str:
        if pid in self.access_denied or pid in self.query_failure:
            return "UNKNOWN"
        current = self.processes.get(pid)
        if current is None or not current.alive:
            return "NOT_FOUND"
        if current.creation_time != creation_time:
            return "PID_REUSED"
        if current.instance_id != instance_id:
            return "UNKNOWN"
        return "MATCH"


class FakeOwnerFence:
    """State model with an independent fake TPM anchor and process observer."""

    def __init__(self) -> None:
        self.tpm = FakeTpmNvCounter()
        self.observer = FakeProcessInstanceObserver()
        self.expected_tpm_identity = "fake-tpm-index-v1"
        self.sqlite_epoch = 0
        self.sqlite_available = True
        self.mutex_held = False
        self.mutex_thread: int | None = None
        self.lease: FakeLease | None = None
        self.durable_owner: tuple[int, int, str, str, int] | None = None
        self.recovery_pending = False
        self.in_flight = 0
        self.quarantined = False
        self.release_succeeds = True
        self.release_intent = False
        self.no_more_operations = False
        self.anchor_quarantined = False

    @property
    def epoch(self) -> int:
        return self.sqlite_epoch

    def acquire(self, *, owner_id: str, guardian_instance_id: str,
                pid: int, creation_time: int, owner_instance_id: str | None = None,
                mutex_result: str = "acquired") -> FakeLease:
        owner_thread_id = threading.get_ident()
        owner_instance_id = owner_instance_id or f"{owner_id}:instance"
        if self.mutex_held:
            raise FenceError("mutex busy")
        if mutex_result not in {"acquired", "abandoned"}:
            raise FenceError("mutex wait failed")
        self.mutex_held = True
        self.mutex_thread = owner_thread_id
        if mutex_result == "abandoned":
            self.recovery_pending = True
            raise FenceError("abandoned mutex requires process observer reconciliation")
        return self._allocate_epoch(owner_id, guardian_instance_id,
                                    pid, creation_time, owner_thread_id, owner_instance_id)

    def complete_abandoned_recovery(self, *, owner_id: str,
                                    guardian_instance_id: str, pid: int,
                                    creation_time: int, owner_instance_id: str | None = None) -> FakeLease:
        owner_thread_id = threading.get_ident()
        owner_instance_id = owner_instance_id or f"{owner_id}:instance"
        if (not self.mutex_held or self.mutex_thread != owner_thread_id
                or not self.recovery_pending or self.durable_owner is None):
            raise FenceError("no matching abandoned recovery hold")
        old_pid, old_creation, _guardian_instance, old_owner_instance, _state, _old_epoch = self.durable_owner
        observed = self.observer.query_prior(pid=old_pid,
                                             creation_time=old_creation,
                                             instance_id=old_owner_instance)
        if observed not in {"NOT_FOUND", "PID_REUSED"}:
            raise FenceError(f"prior process not proven exited: {observed}")
        self.recovery_pending = False
        return self._allocate_epoch(owner_id, guardian_instance_id,
                                    pid, creation_time, owner_thread_id, owner_instance_id)

    def _allocate_epoch(self, owner_id: str, guardian_instance_id: str,
                        pid: int, creation_time: int, owner_thread_id: int,
                        owner_instance_id: str) -> FakeLease:
        try:
            anchor_identity, anchor_value = self.tpm.read()
        except FenceError:
            self.anchor_quarantined = True
            raise FenceError("ANCHOR_QUARANTINED: TPM anchor unavailable")
        if anchor_identity != self.expected_tpm_identity:
            self.anchor_quarantined = True
            raise FenceError("ANCHOR_QUARANTINED: TPM identity mismatch")
        if self.sqlite_epoch > anchor_value:
            self.anchor_quarantined = True
            raise FenceError("ANCHOR_QUARANTINED: SQLite epoch exceeds TPM")
        # Increment independent monotonic anchor before writing the rollbackable DB.
        try:
            self.tpm.increment()
        except FenceError:
            self.anchor_quarantined = True
            raise FenceError("ANCHOR_QUARANTINED: TPM increment failed")
        try:
            read_identity, new_epoch = self.tpm.read()
            if read_identity != self.expected_tpm_identity or new_epoch <= anchor_value:
                raise FenceError("TPM post-increment read did not prove monotonic advance")
        except FenceError:
            self.anchor_quarantined = True
            raise FenceError("ANCHOR_QUARANTINED: TPM post-increment read failed")
        if not self.sqlite_available:
            # TPM has advanced; no lease is issued. A later owner may safely skip a value.
            raise FenceError("SQLite commit failed after TPM increment; fence retained")
        self.sqlite_epoch = new_epoch
        lease = FakeLease(owner_id, new_epoch, pid, creation_time,
                          guardian_instance_id, owner_thread_id, owner_instance_id)
        self.lease = lease
        self.durable_owner = (pid, creation_time, guardian_instance_id,
                              owner_instance_id, "ACTIVE", new_epoch)
        self.observer.register(ProcessRecord(pid, creation_time,
                                             owner_instance_id, True))
        return lease

    def assert_current(self, lease: FakeLease) -> None:
        actual_thread_id = threading.get_ident()
        if self.no_more_operations or self.release_intent:
            raise FenceError("no-more-operations gate closed")
        if (not lease.active or self.lease is not lease or not self.mutex_held
                or self.mutex_thread != actual_thread_id or lease.owner_thread_id != actual_thread_id
                or lease.owner_generation != self.sqlite_epoch):
            raise FenceError("stale, fenced, or wrong-thread owner lease")

    def run_os_operation(self, lease: FakeLease, *, operation):
        self.assert_current(lease)
        self.in_flight += 1
        try:
            return operation()
        finally:
            self.in_flight -= 1

    def release(self, lease: FakeLease) -> None:
        actual_thread_id = threading.get_ident()
        # Validate before committing the irreversible release intent.
        if (not lease.active or self.lease is not lease or not self.mutex_held
                or self.mutex_thread != actual_thread_id or lease.owner_thread_id != actual_thread_id):
            raise FenceError("stale or wrong-thread owner lease")
        if self.in_flight or self.quarantined:
            raise FenceError("listener/operations/resources are not drained")
        if not self.sqlite_available:
            raise FenceError("cannot persist RELEASE_INTENT")
        self.durable_owner = (lease.pid, lease.creation_time,
                              lease.guardian_instance_id, lease.owner_instance_id,
                              "RELEASE_INTENT", lease.owner_generation)
        self.release_intent = True
        self.no_more_operations = True
        if not self.release_succeeds:
            raise FenceError("ReleaseMutex uncertain; no-more-operations remains permanent")
        lease.active = False
        self.lease = None
        self.mutex_held = False
        self.mutex_thread = None

    def crash_owner_thread(self) -> None:
        # The Guardian process may remain alive; observer state is intentionally unchanged.
        if self.lease is not None:
            self.durable_owner = (self.lease.pid, self.lease.creation_time,
                                  self.lease.guardian_instance_id, self.lease.owner_instance_id,
                                  "ACTIVE", self.lease.owner_generation)
            self.lease.active = False
        self.lease = None
        self.mutex_held = False
        self.mutex_thread = None
        self.recovery_pending = False
        self.release_intent = False
        self.no_more_operations = False

    def restore_sqlite_snapshot(self, epoch: int) -> None:
        self.sqlite_epoch = epoch


class FakeOwnerThreadExecutor:
    """A real Python thread around the Fake fence, not a Windows implementation."""

    _STOP = object()

    def __init__(self, fence: FakeOwnerFence, *, owner_id: str,
                 guardian_instance_id: str, pid: int, creation_time: int) -> None:
        self.fence = fence
        self.owner_id = owner_id
        self.guardian_instance_id = guardian_instance_id
        self.pid = pid
        self.creation_time = creation_time
        self.commands: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.finished = threading.Event()
        self.start_error: BaseException | None = None
        self.close_error: BaseException | None = None
        self.lease: FakeLease | None = None
        self.owner_thread_id: int | None = None
        self.closed = False
        self.admission_lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, name="fake-guardian-owner", daemon=True)
        self.thread.start()
        if not self.ready.wait(2):
            raise FenceError("owner thread did not initialize")
        if self.start_error:
            raise self.start_error

    def _run(self) -> None:
        self.owner_thread_id = threading.get_ident()
        try:
            self.lease = self.fence.acquire(
                owner_id=self.owner_id, guardian_instance_id=self.guardian_instance_id,
                pid=self.pid, creation_time=self.creation_time,
                owner_instance_id=f"{self.owner_id}:instance")
        except BaseException as exc:
            self.start_error = exc
            self.ready.set()
            self.finished.set()
            return
        self.ready.set()
        while True:
            item = self.commands.get()
            if item is self._STOP:
                try:
                    self.fence.release(self.lease)
                except BaseException as exc:
                    self.close_error = exc
                self.finished.set()
                return
            operation, done, result = item
            try:
                result["value"] = self.fence.run_os_operation(
                    self.lease, operation=operation)
            except BaseException as exc:
                result["error"] = exc
            finally:
                done.set()

    def submit(self, operation):
        done = threading.Event(); result: dict = {}
        with self.admission_lock:
            if self.closed or self.finished.is_set():
                raise FenceError("owner executor closed")
            self.commands.put((operation, done, result))
        if not done.wait(2):
            raise FenceError("owner command timeout")
        if "error" in result:
            raise result["error"]
        return result.get("value")

    def close(self) -> None:
        with self.admission_lock:
            if self.closed:
                return
            self.closed = True
            self.commands.put(self._STOP)
        if not self.finished.wait(2):
            raise FenceError("owner thread failed to finish")
        self.thread.join(timeout=1)
        if self.close_error:
            raise self.close_error


class GuardianOwnerFenceModelR2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.fence = FakeOwnerFence()

    @staticmethod
    def _capture_error(errors, callback):
        try:
            callback()
        except BaseException as exc:
            errors.append(exc)

    def acquire(self, owner="owner-a", pid=100, creation=1000,
                instance="guardian-a", thread=7):
        return self.fence.acquire(owner_id=owner, guardian_instance_id=instance,
                                  pid=pid, creation_time=creation)

    def abandon(self, lease, *, old_process_alive=True):
        self.fence.crash_owner_thread()
        if not old_process_alive:
            self.fence.observer.terminate(lease.pid)

    def begin_abandoned(self, thread=8):
        with self.assertRaisesRegex(FenceError, "process observer"):
            self.fence.acquire(owner_id="owner-b", guardian_instance_id="guardian-b",
                               pid=200, creation_time=2000,
                               mutex_result="abandoned")

    def recover(self, thread=8, pid=200, creation=2000, instance="guardian-b"):
        return self.fence.complete_abandoned_recovery(
            owner_id="owner-b", guardian_instance_id=instance,
            pid=pid, creation_time=creation)

    def test_first_epoch_comes_from_tpm_counter(self):
        self.assertEqual(self.acquire().owner_generation, 1)
        self.assertEqual(self.fence.tpm.value, 1)

    def test_clean_release_then_new_owner_increments_tpm(self):
        first = self.acquire()
        self.fence.release(first)
        second = self.acquire("owner-b", 101, 2000, "guardian-b", 8)
        self.assertEqual(second.owner_generation, 2)

    def test_sqlite_old_snapshot_cannot_reuse_epoch(self):
        first = self.acquire()
        self.fence.restore_sqlite_snapshot(0)
        self.fence.crash_owner_thread()
        second = self.fence.acquire(owner_id="owner-b", guardian_instance_id="guardian-b",
                                    pid=101, creation_time=2000)
        self.assertGreater(second.owner_generation, first.owner_generation)
        self.assertEqual(self.fence.sqlite_epoch, self.fence.tpm.value)

    def test_sqlite_epoch_ahead_of_tpm_quarantines(self):
        self.fence.sqlite_epoch = 5
        with self.assertRaisesRegex(FenceError, "SQLite epoch exceeds TPM"):
            self.acquire()
        self.assertTrue(self.fence.anchor_quarantined)
        self.assertIsNone(self.fence.lease)

    def test_missing_tpm_anchor_quarantines_without_reprovision(self):
        self.fence.tpm.provisioned = False
        with self.assertRaisesRegex(FenceError, "TPM anchor unavailable"):
            self.acquire()
        self.assertTrue(self.fence.anchor_quarantined)
        self.assertEqual(self.fence.tpm.value, 0)

    def test_tpm_identity_change_quarantines(self):
        self.fence.tpm.identity = "different-index"
        with self.assertRaisesRegex(FenceError, "identity mismatch"):
            self.acquire()
        self.assertTrue(self.fence.anchor_quarantined)

    def test_tpm_increment_failure_quarantines(self):
        self.fence.tpm.increment_available = False
        with self.assertRaisesRegex(FenceError, "TPM increment failed"):
            self.acquire()
        self.assertIsNone(self.fence.lease)

    def test_tpm_increment_before_sqlite_failure_skips_epoch_safely(self):
        self.fence.sqlite_available = False
        with self.assertRaisesRegex(FenceError, "after TPM increment"):
            self.acquire()
        self.assertEqual(self.fence.tpm.value, 1)
        self.assertEqual(self.fence.sqlite_epoch, 0)
        self.assertIsNone(self.fence.lease)
        self.fence.crash_owner_thread()
        self.fence.sqlite_available = True
        next_lease = self.acquire("owner-b", 101, 2000, "guardian-b", 8)
        self.assertEqual(next_lease.owner_generation, 2)

    def test_tpm_post_increment_read_failure_never_issues_lease(self):
        self.fence.tpm.read_available = True
        original_read = self.fence.tpm.read
        calls = {"n": 0}
        def fail_second_read():
            calls["n"] += 1
            if calls["n"] == 2:
                raise FenceError("NV_Read result unknown")
            return original_read()
        self.fence.tpm.read = fail_second_read
        with self.assertRaisesRegex(FenceError, "post-increment read failed"):
            self.acquire()
        self.assertEqual(self.fence.tpm.value, 1)
        self.assertIsNone(self.fence.lease)

    def test_tpm_clear_quarantines_without_reprovision(self):
        self.fence.tpm.provisioned = False
        with self.assertRaisesRegex(FenceError, "ANCHOR_QUARANTINED"):
            self.acquire()
        self.assertTrue(self.fence.anchor_quarantined)

    def test_durable_owner_record_contains_owner_instance_id(self):
        lease = self.acquire()
        self.assertEqual(self.fence.durable_owner[3], lease.owner_instance_id)
        self.assertEqual(self.fence.observer.query_prior(
            pid=lease.pid, creation_time=lease.creation_time,
            instance_id=lease.owner_instance_id), "MATCH")

    def test_concurrent_acquire_is_rejected(self):
        self.acquire()
        with self.assertRaisesRegex(FenceError, "mutex busy"):
            self.acquire("owner-b", 101, 2000, "guardian-b", 8)

    def test_epoch_is_bound_to_owner_thread(self):
        lease = self.acquire()
        errors = []
        worker = threading.Thread(target=lambda: self._capture_error(
            errors, lambda: self.fence.run_os_operation(lease, operation=lambda: None)))
        worker.start(); worker.join(2)
        self.assertEqual(len(errors), 1)
        self.assertRegex(str(errors[0]), "wrong-thread")

    def test_abandoned_mutex_with_old_process_alive_blocks_takeover(self):
        old = self.acquire()
        self.abandon(old, old_process_alive=True)
        self.begin_abandoned()
        with self.assertRaisesRegex(FenceError, "MATCH"):
            self.recover()
        self.assertEqual(self.fence.tpm.value, 1)

    def test_abandoned_recovery_after_old_process_exit_advances_epoch(self):
        old = self.acquire()
        self.abandon(old, old_process_alive=False)
        self.begin_abandoned()
        new = self.recover()
        self.assertEqual(new.owner_generation, old.owner_generation + 1)

    def test_pid_reuse_requires_creation_time_comparison(self):
        old = self.acquire(pid=100, creation=1000, instance="guardian-a")
        self.abandon(old, old_process_alive=True)
        # Same PID now maps to a different creation time: observer classifies PID_REUSED.
        self.fence.observer.register(ProcessRecord(100, 2000, "guardian-new", True))
        self.begin_abandoned()
        new = self.recover()
        self.assertEqual(new.owner_generation, 2)

    def test_observer_access_denied_is_unknown_and_blocks(self):
        old = self.acquire()
        self.abandon(old, old_process_alive=True)
        self.fence.observer.access_denied.add(old.pid)
        self.begin_abandoned()
        with self.assertRaisesRegex(FenceError, "UNKNOWN"):
            self.recover()

    def test_observer_query_failure_is_unknown_and_blocks(self):
        old = self.acquire()
        self.abandon(old, old_process_alive=True)
        self.fence.observer.query_failure.add(old.pid)
        self.begin_abandoned()
        with self.assertRaisesRegex(FenceError, "UNKNOWN"):
            self.recover()

    def test_instance_id_mismatch_is_unknown(self):
        old = self.acquire()
        self.abandon(old, old_process_alive=True)
        self.fence.observer.register(ProcessRecord(old.pid, old.creation_time,
                                                   "different-instance", True))
        self.begin_abandoned()
        with self.assertRaisesRegex(FenceError, "UNKNOWN"):
            self.recover()

    def test_stale_lease_cannot_operate_after_new_epoch(self):
        old = self.acquire()
        self.abandon(old, old_process_alive=False)
        self.begin_abandoned()
        self.recover()
        with self.assertRaisesRegex(FenceError, "stale"):
            self.fence.run_os_operation(old, operation=lambda: None)

    def test_release_refused_while_in_flight_or_quarantined(self):
        lease = self.acquire()
        self.fence.in_flight = 1
        with self.assertRaisesRegex(FenceError, "not drained"):
            self.fence.release(lease)
        self.fence.in_flight = 0
        self.fence.quarantined = True
        with self.assertRaisesRegex(FenceError, "not drained"):
            self.fence.release(lease)
        self.assertTrue(self.fence.mutex_held)

    def test_release_mutex_failure_permanently_closes_os_operations(self):
        lease = self.acquire()
        self.fence.release_succeeds = False
        with self.assertRaisesRegex(FenceError, "no-more-operations"):
            self.fence.release(lease)
        self.assertTrue(self.fence.mutex_held)
        self.assertTrue(self.fence.no_more_operations)
        with self.assertRaisesRegex(FenceError, "no-more-operations"):
            self.fence.run_os_operation(lease, operation=lambda: "forbidden")

    def test_release_intent_is_persisted_before_no_more_operations(self):
        lease = self.acquire()
        self.fence.release(lease)
        self.assertEqual(self.fence.durable_owner[4], "RELEASE_INTENT")
        self.assertTrue(self.fence.no_more_operations)
        self.assertFalse(self.fence.mutex_held)

    def test_wrong_thread_cannot_release(self):
        lease = self.acquire()
        errors = []
        worker = threading.Thread(target=lambda: self._capture_error(errors, lambda: self.fence.release(lease)))
        worker.start(); worker.join(2)
        self.assertEqual(len(errors), 1)
        self.assertRegex(str(errors[0]), "wrong-thread")
        self.assertTrue(self.fence.mutex_held)

    def test_mutex_wait_failure_does_not_issue_lease(self):
        with self.assertRaisesRegex(FenceError, "wait failed"):
            self.fence.acquire(owner_id="a", guardian_instance_id="g",
                               pid=1, creation_time=1,
                               mutex_result="failed")
        self.assertIsNone(self.fence.lease)

    def test_actual_dedicated_python_thread_executes_os_operation(self):
        executor = FakeOwnerThreadExecutor(self.fence, owner_id="thread-owner",
                                           guardian_instance_id="thread-guardian",
                                           pid=333, creation_time=3333)
        caller_thread = threading.get_ident()
        observed = executor.submit(lambda: threading.get_ident())
        self.assertEqual(observed, executor.owner_thread_id)
        self.assertNotEqual(observed, caller_thread)
        with self.assertRaisesRegex(FenceError, "wrong-thread"):
            self.fence.run_os_operation(executor.lease,
                                        operation=lambda: "must-not-run")
        executor.close()
        self.assertFalse(self.fence.mutex_held)

    def test_executor_close_waits_for_in_flight_command_to_drain(self):
        executor = FakeOwnerThreadExecutor(self.fence, owner_id="thread-owner",
                                           guardian_instance_id="thread-guardian",
                                           pid=336, creation_time=3366)
        entered = threading.Event()
        unblock = threading.Event()
        submit_result = {}
        close_result = {}

        def blocking_operation():
            entered.set()
            if not unblock.wait(2):
                raise FenceError("test operation timed out")
            return "drained"

        submitter = threading.Thread(
            target=lambda: submit_result.setdefault("value", executor.submit(blocking_operation)))
        submitter.start()
        self.assertTrue(entered.wait(2))

        def close_executor():
            try:
                executor.close()
                close_result["closed"] = True
            except BaseException as exc:
                close_result["error"] = exc

        closer = threading.Thread(target=close_executor)
        closer.start()
        # The close request is queued behind the in-flight owner command.
        self.assertFalse(self.fence.no_more_operations)
        self.assertTrue(closer.is_alive())
        unblock.set()
        submitter.join(2)
        closer.join(2)
        self.assertFalse(submitter.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(submit_result.get("value"), "drained")
        self.assertTrue(close_result.get("closed"))
        self.assertFalse(self.fence.mutex_held)

    def test_submit_close_race_serializes_queue_admission_and_drains(self):
        executor = FakeOwnerThreadExecutor(self.fence, owner_id="race-owner",
                                           guardian_instance_id="race-guardian",
                                           pid=440, creation_time=4400)
        gate = threading.Event()
        entered = threading.Event()
        results = {}
        def operation():
            entered.set()
            gate.wait(2)
            return "accepted-before-stop"
        submitter = threading.Thread(target=lambda: results.setdefault("submit", executor.submit(operation)))
        submitter.start()
        self.assertTrue(entered.wait(2))
        closer = threading.Thread(target=lambda: results.setdefault("close", executor.close()))
        closer.start()
        gate.set()
        submitter.join(2); closer.join(2)
        self.assertFalse(submitter.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(results.get("submit"), "accepted-before-stop")
        self.assertFalse(self.fence.mutex_held)

    def test_operation_exception_still_drains_before_close(self):
        executor = FakeOwnerThreadExecutor(self.fence, owner_id="exception-owner",
                                           guardian_instance_id="exception-guardian",
                                           pid=441, creation_time=4410)
        def broken():
            raise ValueError("synthetic failure")
        with self.assertRaisesRegex(ValueError, "synthetic failure"):
            executor.submit(broken)
        executor.close()
        self.assertFalse(self.fence.mutex_held)

    def test_executor_rejects_commands_after_close(self):
        executor = FakeOwnerThreadExecutor(self.fence, owner_id="thread-owner",
                                           guardian_instance_id="thread-guardian",
                                           pid=334, creation_time=3344)
        executor.close()
        with self.assertRaisesRegex(FenceError, "closed"):
            executor.submit(lambda: "must-not-run")

    def test_executor_release_failure_keeps_no_more_operations(self):
        self.fence.release_succeeds = False
        executor = FakeOwnerThreadExecutor(self.fence, owner_id="thread-owner",
                                           guardian_instance_id="thread-guardian",
                                           pid=335, creation_time=3355)
        with self.assertRaisesRegex(FenceError, "no-more-operations"):
            executor.close()
        self.assertTrue(self.fence.mutex_held)
        self.assertTrue(self.fence.no_more_operations)
        with self.assertRaisesRegex(FenceError, "closed"):
            executor.submit(lambda: "forbidden")


if __name__ == "__main__":
    unittest.main()

