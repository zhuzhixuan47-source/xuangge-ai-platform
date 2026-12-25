from __future__ import annotations

import unittest
from xg_platform.guardian_tpm_anchor import ObserverDisposition
from xg_platform.windows_guardian_fence import (
    ERROR_INVALID_PARAMETER, WAIT_ABANDONED, WAIT_OBJECT_0, WAIT_TIMEOUT,
    MutexAcquireTimeout, MutexOwnershipLost, ProcessObservation,
    WindowsGlobalMutexGuard, WindowsProcessInstanceObserver, WindowsGuardianFenceError,
)

OWNER = "a" * 32
GUARDIAN = "b" * 32
NAME = "Global\\XG.Guardian.Owner"


class FakeMutexApi:
    def __init__(self, wait_result=WAIT_OBJECT_0, *, release_ok=True, close_ok=True, thread_id=101, thread_error=False):
        self.wait_result, self.release_ok, self.close_ok = wait_result, release_ok, close_ok
        self.thread_id, self.thread_error, self.closed, self.releases = thread_id, thread_error, [], 0

    def create_mutex(self, name): self.name = name; return 55
    def wait(self, handle, timeout_ms): return self.wait_result
    def release(self, handle): self.releases += 1; return self.release_ok
    def close(self, handle): self.closed.append(handle); return self.close_ok
    def current_thread_id(self):
        if self.thread_error: raise OSError("thread id unavailable")
        return self.thread_id


class FakePriorOwnerStore:
    def get_owner_record(self):
        from types import SimpleNamespace
        return SimpleNamespace(state="ACTIVE", pid=123, process_creation_filetime=1234,
            owner_instance_id=OWNER, guardian_instance_id=GUARDIAN)


class FakeProcessApi:
    def __init__(self, *, handle=77, error=0, wait_results=None, creation=1234, close_ok=True, close_error=False, error_error=False):
        self.handle, self.error = handle, error
        self.wait_results = list(wait_results or [WAIT_TIMEOUT, WAIT_TIMEOUT])
        self.creation, self.closed, self.wait_calls = creation, [], 0
        self.close_ok, self.close_error, self.error_error = close_ok, close_error, error_error

    def open_process(self, pid): self.pid = pid; return self.handle
    def wait(self, handle): self.wait_calls += 1; return self.wait_results.pop(0)
    def creation_filetime(self, handle): return self.creation
    def last_error(self):
        if self.error_error: raise OSError("GetLastError failed")
        return self.error
    def close(self, handle):
        if self.close_error: raise OSError("CloseHandle failed")
        if self.close_ok: self.closed.append(handle)
        return self.close_ok


class WindowsGlobalMutexGuardTests(unittest.TestCase):
    def setUp(self):
        # Isolate fake-kernel handles between tests; each test asserts registry semantics itself.
        WindowsGlobalMutexGuard._registry.clear()

    def test_acquire_and_release_on_same_thread(self):
        api = FakeMutexApi(); guard = WindowsGlobalMutexGuard.acquire(NAME, api=api)
        guard.assert_owned_by_current_thread(); guard.release()
        self.assertTrue(guard.released); self.assertEqual((api.releases, api.closed), (1, [55]))
        self.assertNotIn(NAME.casefold(), WindowsGlobalMutexGuard._registry)

    def test_abandoned_mutex_is_fenced_until_explicit_reconciliation(self):
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=FakeMutexApi(WAIT_ABANDONED),
            reconciliation_observer=WindowsProcessInstanceObserver(FakeProcessApi()),
            owner_store=FakePriorOwnerStore())
        self.assertTrue(guard.was_abandoned)
        guard.assert_mutex_held_by_current_thread()
        with self.assertRaises(MutexOwnershipLost): guard.assert_owned_by_current_thread()
        observer = WindowsProcessInstanceObserver(FakeProcessApi())
        self.assertEqual(guard.reconcile_with_observer(), ObserverDisposition.MATCH)
        with self.assertRaises(MutexOwnershipLost): guard.assert_owned_by_current_thread()
        # MATCH leaves the gate closed but can be re-queried later.

    def test_abandoned_mutex_opens_only_for_not_found_or_pid_reused(self):
        for disposition in (ObserverDisposition.NOT_FOUND, ObserverDisposition.PID_REUSED):
            WindowsGlobalMutexGuard._registry.clear()
            observer = WindowsProcessInstanceObserver(FakeProcessApi(
                handle=None, error=ERROR_INVALID_PARAMETER)) if disposition is ObserverDisposition.NOT_FOUND else WindowsProcessInstanceObserver(FakeProcessApi(creation=9999))
            guard = WindowsGlobalMutexGuard.acquire(NAME, api=FakeMutexApi(WAIT_ABANDONED),
                reconciliation_observer=observer, owner_store=FakePriorOwnerStore())
            self.assertEqual(guard.reconcile_with_observer(), disposition)
            guard.assert_owned_by_current_thread(); guard.release()

    def test_timeout_closes_unowned_handle_and_clears_registry(self):
        api = FakeMutexApi(WAIT_TIMEOUT)
        with self.assertRaises(MutexAcquireTimeout): WindowsGlobalMutexGuard.acquire(NAME, api=api)
        self.assertEqual(api.closed, [55]); self.assertNotIn(NAME.casefold(), WindowsGlobalMutexGuard._registry)

    def test_wrong_thread_cannot_assert_or_release(self):
        api = FakeMutexApi(); guard = WindowsGlobalMutexGuard.acquire(NAME, api=api); api.thread_id = 202
        with self.assertRaises(MutexOwnershipLost): guard.assert_owned_by_current_thread()
        with self.assertRaises(MutexOwnershipLost): guard.release()
        self.assertEqual((api.releases, api.closed), (0, []))

    def test_thread_id_mismatch_permanently_poisons_even_if_value_recovers(self):
        api = FakeMutexApi(thread_id=101)
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=api)
        api.thread_id = 202
        with self.assertRaises(MutexOwnershipLost):
            guard.assert_owned_by_current_thread()
        self.assertTrue(guard.poisoned)
        api.thread_id = 101
        with self.assertRaises(MutexOwnershipLost):
            guard.assert_owned_by_current_thread()
        with self.assertRaises(MutexOwnershipLost):
            guard.release()
        self.assertEqual((api.releases, api.closed), (0, []))

    def test_all_guard_security_state_and_identity_slots_are_write_once(self):
        api = FakeMutexApi(WAIT_ABANDONED)
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=api)
        replacements = {
            "_reconciled": True,
            "_owner_thread": __import__("threading").current_thread(),
            "_owner_thread_id": 202,
            "_poisoned": False,
            "_released": True,
            "_closed": True,
            "_handle": 999,
            "_api": FakeMutexApi(),
            "_abandoned": False,
            "_reconciliation_binding": object(),
        }
        for field, value in replacements.items():
            with self.subTest(field=field), self.assertRaises(AttributeError):
                setattr(guard, field, value)
        with self.assertRaises(MutexOwnershipLost):
            guard.assert_owned_by_current_thread()
        self.assertFalse(guard.poisoned)
        self.assertEqual(api.releases, 0)

    def test_unreconciled_gate_cannot_be_opened_by_normal_slot_assignment(self):
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=FakeMutexApi(WAIT_ABANDONED))
        with self.assertRaises(AttributeError):
            guard._reconciled = True
        with self.assertRaises(MutexOwnershipLost):
            guard.assert_owned_by_current_thread()
        self.assertEqual(guard._api.releases, 0)

    def test_dead_owner_thread_cannot_be_replaced_or_unpoisoned(self):
        import threading
        api = FakeMutexApi()
        holder = {}
        def acquire_in_thread():
            holder["guard"] = WindowsGlobalMutexGuard.acquire(NAME, api=api)
        t = threading.Thread(target=acquire_in_thread); t.start(); t.join()
        guard = holder["guard"]
        with self.assertRaises(MutexOwnershipLost):
            guard.assert_mutex_held_by_current_thread()
        self.assertTrue(guard.poisoned)
        for field, value in (("_owner_thread", threading.current_thread()), ("_poisoned", False)):
            with self.assertRaises(AttributeError):
                setattr(guard, field, value)
        with self.assertRaises(MutexOwnershipLost):
            guard.release()
        self.assertEqual(api.releases, 0)

    def test_release_failure_permanently_poisons_and_retains_handle(self):
        api = FakeMutexApi(release_ok=False); guard = WindowsGlobalMutexGuard.acquire(NAME, api=api)
        with self.assertRaises(MutexOwnershipLost): guard.release()
        self.assertTrue(guard.poisoned)
        with self.assertRaises(MutexOwnershipLost): guard.assert_owned_by_current_thread()
        self.assertEqual((api.releases, api.closed), (1, []))
        self.assertIs(WindowsGlobalMutexGuard._registry[NAME.casefold()], guard)

    def test_close_failure_after_release_is_retryable_without_releasing_twice(self):
        api = FakeMutexApi(close_ok=False); guard = WindowsGlobalMutexGuard.acquire(NAME, api=api)
        with self.assertRaises(RuntimeError): guard.release()
        self.assertTrue(guard.released); self.assertTrue(guard.poisoned)
        self.assertIs(WindowsGlobalMutexGuard._registry[NAME.casefold()], guard)
        with self.assertRaises(WindowsGuardianFenceError): guard.retry_close_after_release()
        self.assertEqual(api.releases, 1)
        api.close_ok = True
        guard.retry_close_after_release()
        self.assertTrue(guard._closed)
        self.assertTrue(guard.poisoned)  # cleanup does not resurrect ownership
        self.assertEqual(api.releases, 1)
        self.assertNotIn(NAME.casefold(), WindowsGlobalMutexGuard._registry)
        guard.retry_close_after_release()  # idempotent after confirmed close

    def test_close_retry_requires_original_owner_thread(self):
        api = FakeMutexApi(close_ok=False); guard = WindowsGlobalMutexGuard.acquire(NAME, api=api)
        with self.assertRaises(RuntimeError): guard.release()
        api.close_ok = True
        outcomes = []
        import threading
        def wrong_thread():
            try: guard.retry_close_after_release()
            except MutexOwnershipLost: outcomes.append("blocked")
        t = threading.Thread(target=wrong_thread); t.start(); t.join()
        self.assertEqual(outcomes, ["blocked"])
        self.assertFalse(guard._closed)
        guard.retry_close_after_release()
        self.assertTrue(guard._closed)
        self.assertEqual(api.releases, 1)

    def test_rejects_non_global_mutex_names(self):
        with self.assertRaises(ValueError): WindowsGlobalMutexGuard.acquire("Local\\not-global", api=FakeMutexApi())

    def test_timeout_close_failure_keeps_unowned_handle_quarantined(self):
        api = FakeMutexApi(wait_result=WAIT_TIMEOUT, close_ok=False)
        with self.assertRaises(MutexAcquireTimeout):
            WindowsGlobalMutexGuard.acquire(NAME, api=api)
        entry = WindowsGlobalMutexGuard._registry[NAME.casefold()]
        self.assertEqual(entry[0], "UNOWNED_HANDLE_CLOSE_FAILED")
        self.assertEqual(entry[2], 55)
        self.assertEqual(api.releases, 0)
        with self.assertRaises(WindowsGuardianFenceError):
            WindowsGlobalMutexGuard.acquire(NAME, api=FakeMutexApi())

    def test_32_thread_same_name_acquire_has_single_winner_and_no_registry_leak(self):
        import threading
        class BlockingCreateApi(FakeMutexApi):
            def __init__(self):
                super().__init__()
                self.create_entered = threading.Event()
                self.allow_create = threading.Event()
                self.create_count = 0
                self.creator_ident = None
                self.lock = threading.Lock()
            def create_mutex(self, name):
                with self.lock:
                    self.create_count += 1
                    self.creator_ident = threading.get_ident()
                self.create_entered.set()
                if not self.allow_create.wait(5):
                    raise TimeoutError("test create gate timed out")
                return 55

        api = BlockingCreateApi()
        barrier = threading.Barrier(32)
        outcomes = []
        outcome_lock = threading.Lock()
        blocked_count = 0
        blocked_done = threading.Event()
        threads = []
        def contender():
            nonlocal blocked_count
            barrier.wait(timeout=5)
            try:
                guard = WindowsGlobalMutexGuard.acquire(NAME, api=api)
                if not blocked_done.wait(5):
                    raise TimeoutError("losing contenders did not observe held mutex")
                guard.release()
                result = "winner"
            except WindowsGuardianFenceError:
                with outcome_lock:
                    blocked_count += 1
                    outcomes.append("blocked")
                    if blocked_count == 31:
                        blocked_done.set()
                return
            except Exception as exc:
                result = "unexpected:" + type(exc).__name__
            with outcome_lock:
                outcomes.append(result)

        for _ in range(32):
            thread = threading.Thread(target=contender)
            threads.append(thread)
            thread.start()
        self.assertTrue(api.create_entered.wait(5), "no contender entered mutex creation")
        # Contenders wait behind the creator's acquisition path. Release the
        # deterministic create gate before joining any contender.
        api.allow_create.set()
        for thread in threads:
            thread.join(5)
            self.assertFalse(thread.is_alive(), "contender did not finish")
        self.assertEqual(outcomes.count("winner"), 1)
        self.assertEqual(outcomes.count("blocked"), 31)
        self.assertFalse(any(value.startswith("unexpected:") for value in outcomes))
        self.assertEqual(api.create_count, 1)
        self.assertEqual(api.releases, 1)
        self.assertEqual(api.closed, [55])
        self.assertNotIn(NAME.casefold(), WindowsGlobalMutexGuard._registry)

    def test_same_process_duplicate_acquire_is_rejected(self):
        api = FakeMutexApi(); guard = WindowsGlobalMutexGuard.acquire(NAME, api=api)
        with self.assertRaises(WindowsGuardianFenceError): WindowsGlobalMutexGuard.acquire("Global\\xg.guardian.owner", api=FakeMutexApi())
        self.assertEqual(guard._handle, 55); guard.release()

    def test_thread_id_query_failure_after_acquire_quarantines_handle(self):
        api = FakeMutexApi(thread_error=True)
        with self.assertRaises(WindowsGuardianFenceError): WindowsGlobalMutexGuard.acquire(NAME, api=api)
        entry = WindowsGlobalMutexGuard._registry[NAME.casefold()]
        self.assertEqual(entry[0], "ACQUIRED_IDENTITY_UNKNOWN")
        self.assertEqual(entry[2], 55); self.assertEqual(api.closed, []); self.assertEqual(api.releases, 0)


class WindowsProcessInstanceObserverTests(unittest.TestCase):
    def setUp(self):
        WindowsGlobalMutexGuard._registry.clear()

    def query(self, api, pid=123, creation=1234):
        return WindowsProcessInstanceObserver(api).query(pid=pid, process_creation_filetime=creation,
            owner_instance_id=OWNER, guardian_instance_id=GUARDIAN)

    def test_exact_live_pid_and_creation_time_is_match_and_coordinator_enum(self):
        api = FakeProcessApi(); result = self.query(api)
        self.assertEqual(result, ObserverDisposition.MATCH)
        self.assertIs(type(result), ObserverDisposition)
        self.assertEqual((api.wait_calls, api.closed), (2, [77]))

    def test_different_creation_time_is_pid_reused(self):
        self.assertEqual(self.query(FakeProcessApi(creation=9999)), ObserverDisposition.PID_REUSED)

    def test_missing_pid_is_not_found_only_for_invalid_parameter(self):
        self.assertEqual(self.query(FakeProcessApi(handle=None, error=ERROR_INVALID_PARAMETER)), ObserverDisposition.NOT_FOUND)
        self.assertEqual(self.query(FakeProcessApi(handle=None, error=5)), ObserverDisposition.UNKNOWN)

    def test_last_error_exception_maps_to_unknown(self):
        self.assertEqual(self.query(FakeProcessApi(handle=None, error_error=True)), ObserverDisposition.UNKNOWN)

    def test_signaled_process_is_not_found(self):
        api = FakeProcessApi(wait_results=[WAIT_OBJECT_0]); self.assertEqual(self.query(api), ObserverDisposition.NOT_FOUND)

    def test_unexpected_wait_result_is_unknown(self):
        self.assertEqual(self.query(FakeProcessApi(wait_results=[0xFFFFFFFF])), ObserverDisposition.UNKNOWN)

    def test_process_exit_between_liveness_checks_is_not_found(self):
        api = FakeProcessApi(wait_results=[WAIT_TIMEOUT, WAIT_OBJECT_0])
        self.assertEqual(self.query(api), ObserverDisposition.NOT_FOUND); self.assertEqual(api.wait_calls, 2)

    def test_invalid_pid_and_filetime_widths_rejected(self):
        for pid in (0, -1, 0x100000000):
            with self.assertRaises(ValueError): self.query(FakeProcessApi(), pid=pid)
        for creation in (-1, 0x10000000000000000):
            with self.assertRaises(ValueError): self.query(FakeProcessApi(), creation=creation)

    def test_observed_filetime_overflow_maps_to_unknown(self):
        self.assertEqual(self.query(FakeProcessApi(creation=0x10000000000000000)), ObserverDisposition.UNKNOWN)

    def test_closehandle_false_is_visible_and_retryable(self):
        api = FakeProcessApi(close_ok=False); observer = WindowsProcessInstanceObserver(api)
        result = observer.query(pid=123, process_creation_filetime=1234, owner_instance_id=OWNER, guardian_instance_id=GUARDIAN)
        self.assertEqual(result, ObserverDisposition.UNKNOWN); self.assertEqual(observer.pending_close_count, 1)
        api.close_ok = True
        self.assertEqual(observer.retry_pending_closes(), 0); self.assertEqual(api.closed, [77])

    def test_closehandle_exception_is_visible_and_retryable(self):
        api = FakeProcessApi(close_error=True); observer = WindowsProcessInstanceObserver(api)
        result = observer.query(pid=123, process_creation_filetime=1234, owner_instance_id=OWNER, guardian_instance_id=GUARDIAN)
        self.assertEqual(result, ObserverDisposition.UNKNOWN); self.assertEqual(observer.pending_close_count, 1)
        api.close_error = False
        self.assertEqual(observer.retry_pending_closes(), 0); self.assertEqual(api.closed, [77])


    def test_bare_enum_cannot_complete_reconciliation(self):
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=FakeMutexApi(WAIT_ABANDONED))
        self.assertFalse(hasattr(guard, "complete_reconciliation"))
        import inspect
        self.assertEqual(len(inspect.signature(guard.reconcile_with_observer).parameters), 0)
        with self.assertRaises(MutexOwnershipLost):
            guard.assert_owned_by_current_thread()
        self.assertEqual(guard._api.releases, 0)

    def test_reconciliation_reads_identity_from_durable_owner_store(self):
        class RecordingObserver:
            def __init__(self): self.args = None
            def query(self, **kwargs):
                self.args = kwargs
                return ObserverDisposition.NOT_FOUND
        observer = RecordingObserver()
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=FakeMutexApi(WAIT_ABANDONED),
            reconciliation_observer=observer, owner_store=FakePriorOwnerStore())
        guard.reconcile_with_observer()
        self.assertEqual(observer.args, {"pid": 123, "process_creation_filetime": 1234,
            "owner_instance_id": OWNER, "guardian_instance_id": GUARDIAN})
        guard.release()

    def test_reconciliation_dependencies_cannot_be_replaced_after_acquire(self):
        class RecordingObserver:
            def __init__(self): self.calls = 0
            def query(self, **kwargs):
                self.calls += 1
                return ObserverDisposition.MATCH
        original = RecordingObserver()
        store = FakePriorOwnerStore()
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=FakeMutexApi(WAIT_ABANDONED),
            reconciliation_observer=original, owner_store=store)
        class ForgedObserver:
            def query(self, **kwargs): return ObserverDisposition.NOT_FOUND
        from types import SimpleNamespace
        forged_prior = SimpleNamespace(state="ACTIVE", pid=999, process_creation_filetime=9999,
            owner_instance_id="c" * 32, guardian_instance_id="d" * 32)
        # Mutating dependency instances after acquire must not replace the captured
        # bound callables for this Mutex acquisition.
        original.query = ForgedObserver().query
        store.get_owner_record = lambda: forged_prior
        for field, value in (("_reconciliation_observer", ForgedObserver()),
                             ("_owner_store", FakePriorOwnerStore()),
                             ("_reconciliation_binding", object())):
            with self.assertRaises(AttributeError):
                setattr(guard, field, value)
        self.assertEqual(guard.reconcile_with_observer(), ObserverDisposition.MATCH)
        self.assertEqual(original.calls, 1)
        with self.assertRaises(MutexOwnershipLost):
            guard.assert_owned_by_current_thread()
        self.assertEqual(guard._api.releases, 0)

    def test_invalid_or_unowned_persisted_identity_cannot_open_gate(self):
        from types import SimpleNamespace
        class InvalidStore:
            def get_owner_record(self):
                return SimpleNamespace(state="UNOWNED", pid=None,
                    process_creation_filetime=None, owner_instance_id=None,
                    guardian_instance_id=None)
        observer = WindowsProcessInstanceObserver(FakeProcessApi(handle=None, error=ERROR_INVALID_PARAMETER))
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=FakeMutexApi(WAIT_ABANDONED),
            reconciliation_observer=observer, owner_store=InvalidStore())
        with self.assertRaises(MutexOwnershipLost):
            guard.reconcile_with_observer()
        with self.assertRaises(MutexOwnershipLost): guard.assert_owned_by_current_thread()
        self.assertEqual(guard._api.releases, 0)

    def test_match_then_not_found_can_be_requeried_without_poison(self):
        class SequencedObserver:
            def __init__(self): self.calls = 0
            def query(self, **kwargs):
                self.calls += 1
                return (ObserverDisposition.MATCH if self.calls == 1
                    else ObserverDisposition.NOT_FOUND)
        observer = SequencedObserver()
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=FakeMutexApi(WAIT_ABANDONED),
            reconciliation_observer=observer, owner_store=FakePriorOwnerStore())
        self.assertEqual(guard.reconcile_with_observer(), ObserverDisposition.MATCH)
        with self.assertRaises(MutexOwnershipLost): guard.assert_owned_by_current_thread()
        self.assertEqual(guard.reconcile_with_observer(), ObserverDisposition.NOT_FOUND)
        guard.assert_owned_by_current_thread(); guard.release()

    def test_thread_id_reuse_does_not_transfer_guard(self):
        import threading
        api = FakeMutexApi(thread_id=101)
        guard = WindowsGlobalMutexGuard.acquire(NAME, api=api)
        outcomes = []
        def other_thread():
            api.thread_id = 101  # Simulate recycled DWORD value.
            try: guard.assert_owned_by_current_thread()
            except MutexOwnershipLost: outcomes.append("blocked")
        t = threading.Thread(target=other_thread); t.start(); t.join()
        self.assertEqual(outcomes, ["blocked"])
        self.assertTrue(guard.poisoned)
        self.assertEqual(api.releases, 0)
        with self.assertRaises(MutexOwnershipLost):
            guard.release()

    def test_pending_close_registry_is_serialized_under_concurrent_queries_and_retries(self):
        import threading
        observer = WindowsProcessInstanceObserver(FakeProcessApi(close_ok=False))
        errors = []
        def query_one():
            try:
                observer.query(pid=123, process_creation_filetime=1234,
                    owner_instance_id=OWNER, guardian_instance_id=GUARDIAN)
            except Exception as exc: errors.append(exc)
        threads = [threading.Thread(target=query_one) for _ in range(12)]
        for t in threads: t.start()
        for t in threads: t.join()
        self.assertEqual(errors, [])
        self.assertEqual(observer.pending_close_count, 12)
        # A concurrent retry/query wave must retain a coherent registry.
        observer._api.close_ok = True
        retries = [threading.Thread(target=observer.retry_pending_closes) for _ in range(4)]
        for t in retries: t.start()
        for t in retries: t.join()
        self.assertEqual(observer.pending_close_count, 0)

    def test_invalid_identity_is_rejected(self):
        with self.assertRaises(ValueError):
            WindowsProcessInstanceObserver(FakeProcessApi()).query(pid=123, process_creation_filetime=1234,
                owner_instance_id="caller-supplied-exit-flag", guardian_instance_id=GUARDIAN)


if __name__ == "__main__": unittest.main()

