import threading
import time
import unittest
from concurrent.futures import TimeoutError

from xg_platform.guardian_owner_thread import (
    GuardianOwnerThread, OwnerThreadError, OwnerThreadState,
)


class FakeGuard:
    def __init__(self, *, abandoned=False, reconcile_result=None, fail_assert_at=None,
                 fail_release=False):
        self.was_abandoned = abandoned
        self.reconcile_result = reconcile_result
        self.fail_assert_at = fail_assert_at
        self.fail_release = fail_release
        self.owner_ident = None
        self.assert_calls = 0
        self.reconcile_calls = 0
        self.release_calls = 0

    def bind_owner(self):
        self.owner_ident = threading.get_ident()

    def _check_thread(self):
        if self.owner_ident != threading.get_ident():
            raise RuntimeError("wrong thread")

    def reconcile_with_observer(self):
        self._check_thread()
        self.reconcile_calls += 1
        if self.reconcile_result is False:
            raise RuntimeError("observer unresolved")

    def assert_owned_by_current_thread(self):
        self._check_thread()
        self.assert_calls += 1
        if self.fail_assert_at == self.assert_calls:
            raise RuntimeError("ownership uncertain")

    def release(self):
        self._check_thread()
        self.release_calls += 1
        if self.fail_release:
            raise RuntimeError("release failed")


class GuardianOwnerThreadTests(unittest.TestCase):
    def make(self, guard=None, handlers=None, **kwargs):
        guard = guard or FakeGuard()
        def acquire():
            guard.bind_owner()
            return guard
        queue = GuardianOwnerThread(acquire_guard=acquire,
            handlers=handlers or {"echo": lambda value: value}, **kwargs)
        return queue, guard

    def test_acquire_commands_and_release_all_run_on_same_dedicated_thread(self):
        seen = []
        guard = FakeGuard()
        queue, guard = self.make(guard, {"record": lambda: seen.append(threading.get_ident()) or "ok"})
        caller = threading.get_ident()
        queue.start()
        owner = queue.owner_thread_ident
        self.assertNotEqual(owner, caller)
        self.assertEqual(queue.submit("record").result(1), "ok")
        queue.stop()
        self.assertEqual(seen, [owner])
        self.assertEqual(guard.owner_ident, owner)
        self.assertEqual(guard.release_calls, 1)
        self.assertEqual(queue.state, OwnerThreadState.STOPPED)

    def test_abandoned_acquisition_reconciles_before_ready_or_commands(self):
        order = []
        guard = FakeGuard(abandoned=True)
        queue, _ = self.make(guard, {"op": lambda: order.append("operation")})
        original = guard.reconcile_with_observer
        def reconcile():
            order.append("reconcile")
            original()
        guard.reconcile_with_observer = reconcile
        queue.start()
        queue.submit("op").result(1)
        queue.stop()
        self.assertEqual(order, ["reconcile", "operation"])

    def test_abandoned_without_reconciliation_fails_before_ready(self):
        class NoReconcile(FakeGuard):
            reconcile_with_observer = None
        guard = NoReconcile(abandoned=True)
        queue, _ = self.make(guard)
        with self.assertRaises(OwnerThreadError):
            queue.start()
        self.assertEqual(queue.state, OwnerThreadState.FENCED)
        self.assertEqual(guard.release_calls, 0)
        self.assertTrue(queue.worker_alive)

    def test_reconciliation_failure_prevents_all_operations_and_release(self):
        guard = FakeGuard(abandoned=True, reconcile_result=False)
        called = []
        queue, _ = self.make(guard, {"op": lambda: called.append(1)})
        with self.assertRaises(OwnerThreadError):
            queue.start()
        self.assertEqual(called, [])
        self.assertEqual(guard.release_calls, 0)

    def test_unknown_command_rejected_without_queueing(self):
        queue, _ = self.make()
        queue.start()
        with self.assertRaises(OwnerThreadError):
            queue.submit("arbitrary-shell", "whoami")
        queue.stop()

    def test_queue_capacity_is_enforced(self):
        entered = threading.Event()
        unblock = threading.Event()
        def slow():
            entered.set()
            unblock.wait(1)
        queue, _ = self.make(handlers={"slow": slow}, queue_capacity=1)
        queue.start()
        first = queue.submit("slow")
        self.assertTrue(entered.wait(1))
        second = queue.submit("slow")
        with self.assertRaises(OwnerThreadError):
            queue.submit("slow")
        unblock.set()
        first.result(1); second.result(1)
        queue.stop()

    def test_stop_rejects_new_commands_and_drains_accepted_commands_before_release(self):
        order = []
        entered = threading.Event()
        unblock = threading.Event()
        def slow(value):
            entered.set(); unblock.wait(1); order.append(value); return value
        guard = FakeGuard()
        queue, _ = self.make(guard, {"slow": slow})
        queue.start()
        future = queue.submit("slow", "accepted")
        self.assertTrue(entered.wait(1))
        stopper = threading.Thread(target=queue.stop)
        stopper.start()
        deadline = time.monotonic() + 1
        while queue.state is not OwnerThreadState.DRAINING and time.monotonic() < deadline:
            time.sleep(.005)
        with self.assertRaises(OwnerThreadError):
            queue.submit("slow", "late")
        unblock.set()
        stopper.join(1)
        self.assertFalse(stopper.is_alive())
        self.assertEqual(future.result(1), "accepted")
        self.assertEqual(order, ["accepted"])
        self.assertEqual(guard.release_calls, 1)
        self.assertEqual(queue.state, OwnerThreadState.STOPPED)

    def test_unconfirmed_drain_cancels_release_and_retains_guard(self):
        entered = threading.Event()
        unblock = threading.Event()
        guard = FakeGuard()
        queue, _ = self.make(guard, {"slow": lambda: (entered.set(), unblock.wait(1))},
                             shutdown_timeout=.05)
        queue.start()
        future = queue.submit("slow")
        self.assertTrue(entered.wait(1))
        with self.assertRaisesRegex(OwnerThreadError, "drain not confirmed"):
            queue.stop()
        unblock.set()
        future.result(1)
        time.sleep(.05)
        self.assertEqual(guard.release_calls, 0)
        self.assertEqual(queue.state, OwnerThreadState.FENCED)
        self.assertTrue(queue.worker_alive)

    def test_dispatch_intent_claim_and_running_cas_happen_before_handler(self):
        events=[]
        callbacks=(
            lambda request_id,generation,digest: events.append(("CLAIMED",threading.get_ident())) or True,
            lambda request_id,generation,digest: events.append(("RUNNING",threading.get_ident())) or True,
            lambda request_id,generation,digest: events.append(("COMPLETED",threading.get_ident())) or True,
        )
        queue,_=self.make(handlers={"dispatch":lambda value: events.append(("HANDLER",threading.get_ident())) or value},
            claim_dispatch_intent=callbacks[0],start_dispatch_intent=callbacks[1],complete_dispatch_intent=callbacks[2],
            dispatch_only=True)
        from xg_platform.guardian_owner_thread import _create_dispatcher_submit_capability
        capability=_create_dispatcher_submit_capability(queue)
        queue.start()
        future=capability.submit("a"*32,7,"b"*64,"dispatch","payload")
        self.assertEqual(future.result(1),"payload")
        queue.stop()
        self.assertEqual([item[0] for item in events],["CLAIMED","RUNNING","HANDLER","COMPLETED"])
        self.assertEqual(len({item[1] for item in events}),1)
        self.assertEqual(events[0][1],queue.owner_thread_ident)

    def test_dispatch_only_thread_has_separate_allowlisted_owner_control_channel(self):
        from xg_platform.guardian_owner_thread import (
            _create_dispatcher_submit_capability, _create_owner_control_capability,
        )
        events=[]
        callbacks=(
            lambda *args: events.append("CLAIMED") or True,
            lambda *args: events.append("RUNNING") or True,
            lambda *args: events.append("COMPLETED") or True,
        )
        queue,_=self.make(handlers={
            "acquire_generation":lambda: events.append(("GENERATION",threading.get_ident())) or "lease",
            "dispatch":lambda value: events.append(("HANDLER",threading.get_ident())) or value,
        },claim_dispatch_intent=callbacks[0],start_dispatch_intent=callbacks[1],
          complete_dispatch_intent=callbacks[2],dispatch_only=True,
          control_commands=frozenset({"acquire_generation"}))
        control=_create_owner_control_capability(queue)
        dispatch=_create_dispatcher_submit_capability(queue)
        queue.start()
        self.assertEqual(control.submit("acquire_generation").result(1),"lease")
        self.assertEqual(dispatch.submit("a"*32,7,"b"*64,"dispatch","payload").result(1),"payload")
        with self.assertRaises(OwnerThreadError):
            queue.submit("acquire_generation")
        with self.assertRaises(OwnerThreadError):
            control.submit("dispatch","must-not-run")
        queue.stop()
        self.assertEqual(events[0][0],"GENERATION")
        self.assertEqual(events[1],"CLAIMED")
        self.assertEqual(events[2],"RUNNING")
        self.assertEqual(events[3][0],"HANDLER")
        self.assertEqual(events[4],"COMPLETED")
        self.assertEqual(events[0][1],events[3][1])
        self.assertEqual(events[0][1],queue.owner_thread_ident)

    def test_dispatch_claim_failure_fences_and_never_calls_handler(self):
        called=[]
        queue,_=self.make(handlers={"dispatch":lambda: called.append(True)},
            claim_dispatch_intent=lambda *args:False,
            start_dispatch_intent=lambda *args:True,
            complete_dispatch_intent=lambda *args:True,dispatch_only=True)
        from xg_platform.guardian_owner_thread import _create_dispatcher_submit_capability
        capability=_create_dispatcher_submit_capability(queue)
        queue.start()
        future=capability.submit("a"*32,7,"b"*64,"dispatch")
        with self.assertRaises(OwnerThreadError): future.result(1)
        self.assertEqual(called,[])
        self.assertEqual(queue.state,OwnerThreadState.FENCED)
        self.assertTrue(queue.worker_alive)

    def test_dispatch_only_owner_thread_rejects_ordinary_submit(self):
        queue,_=self.make(handlers={"dispatch":lambda:None},
            claim_dispatch_intent=lambda *args:True,
            start_dispatch_intent=lambda *args:True,
            complete_dispatch_intent=lambda *args:True,
            dispatch_only=True)
        queue.start()
        with self.assertRaises(OwnerThreadError):
            queue.submit("dispatch")
        queue.stop()

    def test_dispatch_generation_type_is_strict_before_enqueue(self):
        queue,_=self.make(handlers={"dispatch":lambda:None},
            claim_dispatch_intent=lambda *args:True,
            start_dispatch_intent=lambda *args:True,
            complete_dispatch_intent=lambda *args:True,dispatch_only=True)
        from xg_platform.guardian_owner_thread import _create_dispatcher_submit_capability
        capability=_create_dispatcher_submit_capability(queue)
        queue.start()
        with self.assertRaises(OwnerThreadError):
            capability.submit("a"*32,True,"b"*64,"dispatch")
        queue.stop()

    def test_handler_exception_fences_queue_and_never_releases_guard(self):
        guard = FakeGuard()
        queue, _ = self.make(guard, {"bad": lambda: (_ for _ in ()).throw(RuntimeError("uncertain")),
                                     "ok": lambda: "ok"})
        queue.start()
        future = queue.submit("bad")
        with self.assertRaises(RuntimeError):
            future.result(1)
        deadline = time.monotonic() + 1
        while queue.state is not OwnerThreadState.FENCED and time.monotonic() < deadline:
            time.sleep(.005)
        with self.assertRaises(OwnerThreadError):
            queue.submit("ok")
        self.assertEqual(guard.release_calls, 0)

    def test_ownership_loss_after_handler_result_does_not_report_success(self):
        guard = FakeGuard(fail_assert_at=3)
        queue, _ = self.make(guard, {"op": lambda: "computed"})
        queue.start()
        future = queue.submit("op")
        with self.assertRaises(RuntimeError):
            future.result(1)
        self.assertEqual(guard.release_calls, 0)
        self.assertEqual(queue.state, OwnerThreadState.FENCED)

    def test_release_failure_keeps_fenced_state(self):
        guard = FakeGuard(fail_release=True)
        queue, _ = self.make(guard)
        queue.start()
        with self.assertRaises(OwnerThreadError):
            queue.stop()
        self.assertEqual(guard.release_calls, 1)
        self.assertEqual(queue.state, OwnerThreadState.OWNERSHIP_UNKNOWN)
        self.assertTrue(queue.worker_alive)

    def test_queue_can_only_start_once(self):
        queue, _ = self.make()
        queue.start()
        queue.stop()
        with self.assertRaises(OwnerThreadError):
            queue.start()

    def test_owner_thread_cannot_stop_itself(self):
        holder = {}
        queue, _ = self.make(handlers={"self-stop": lambda: holder["q"].stop()})
        holder["q"] = queue
        queue.start()
        with self.assertRaises(OwnerThreadError):
            queue.submit("self-stop").result(1)
        self.assertEqual(queue.state, OwnerThreadState.FENCED)


    def test_owner_thread_ordinary_state_and_handler_replacement_is_blocked(self):
        queue, _ = self.make()
        queue.start()
        for field, value in (("_state", OwnerThreadState.READY), ("_guard", None),
                             ("_handlers", {"evil": lambda: None}),
                             ("_acquire_guard", lambda: None),
                             ("_thread", threading.current_thread())):
            with self.assertRaises((AttributeError, TypeError)):
                setattr(queue, field, value)
        self.assertFalse(hasattr(queue, "_guard"))
        self.assertFalse(hasattr(queue, "_handlers"))
        self.assertFalse(hasattr(queue, "_set_state"))
        with self.assertRaises(AttributeError):
            _ = queue._guard
        with self.assertRaises(AttributeError):
            _ = queue._handlers
        queue.stop()

    def test_unconfirmed_drain_rejects_not_yet_started_commands(self):
        entered = threading.Event()
        unblock = threading.Event()
        guard = FakeGuard()
        queue, _ = self.make(guard, {"slow": lambda: (entered.set(), unblock.wait(1)),
                                     "echo": lambda value: value},
                             queue_capacity=2, shutdown_timeout=.05)
        queue.start()
        active = queue.submit("slow")
        self.assertTrue(entered.wait(1))
        pending = queue.submit("echo", "must-not-run")
        with self.assertRaises(OwnerThreadError):
            queue.stop()
        unblock.set()
        active.result(1)
        with self.assertRaises(OwnerThreadError):
            pending.result(1)
        deadline = time.monotonic() + 1
        while queue.state is not OwnerThreadState.FENCED and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertEqual(guard.release_calls, 0)
        self.assertEqual(queue.state, OwnerThreadState.FENCED)
        self.assertTrue(queue.worker_alive)

    def test_real_guard_adapter_calls_are_confined_to_owner_thread(self):
        from xg_platform.windows_guardian_fence import WindowsGlobalMutexGuard, WAIT_OBJECT_0
        class Api:
            def __init__(self): self.calls = []
            def create_mutex(self, name): self.calls.append(("create", threading.get_native_id())); return 778
            def wait(self, handle, timeout_ms): self.calls.append(("wait", threading.get_native_id())); return WAIT_OBJECT_0
            def current_thread_id(self): return threading.get_native_id()
            def release(self, handle): self.calls.append(("release", threading.get_native_id())); return True
            def close(self, handle): self.calls.append(("close", threading.get_native_id())); return True
        api = Api()
        name = "Global\\XG-OWNER-THREAD-" + str(time.time_ns())
        queue = GuardianOwnerThread(
            acquire_guard=lambda: WindowsGlobalMutexGuard.acquire(name, api=api),
            handlers={"probe": lambda: threading.get_native_id()},
        )
        queue.start()
        owner_id = queue.owner_thread_ident
        self.assertEqual(queue.submit("probe").result(1), owner_id)
        queue.stop()
        self.assertEqual({thread_id for _, thread_id in api.calls}, {owner_id})


    def test_release_timeout_reports_in_progress_and_does_not_claim_cancelled(self):
        entered = threading.Event()
        unblock = threading.Event()
        class SlowRelease(FakeGuard):
            def release(self):
                self._check_thread()
                self.release_calls += 1
                entered.set()
                unblock.wait(1)
        guard = SlowRelease()
        queue, _ = self.make(guard, shutdown_timeout=.05)
        queue.start()
        with self.assertRaisesRegex(OwnerThreadError, "IN_PROGRESS.*UNKNOWN.*not cancelled"):
            queue.stop()
        self.assertTrue(entered.is_set())
        self.assertEqual(queue.state, OwnerThreadState.RELEASE_IN_PROGRESS)
        self.assertTrue(queue.worker_alive)
        unblock.set()
        deadline = time.monotonic() + 1
        while queue.state is not OwnerThreadState.STOPPED and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertEqual(queue.state, OwnerThreadState.STOPPED)
        self.assertFalse(queue.worker_alive)

    def test_fenced_worker_remains_alive_after_handler_exception(self):
        guard = FakeGuard()
        queue, _ = self.make(guard, {"bad": lambda: (_ for _ in ()).throw(RuntimeError("x"))})
        queue.start()
        with self.assertRaises(RuntimeError):
            queue.submit("bad").result(1)
        deadline = time.monotonic() + 1
        while not queue.worker_alive and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(queue.worker_alive)
        self.assertEqual(queue.state, OwnerThreadState.FENCED)
        self.assertEqual(guard.release_calls, 0)


    def test_startup_timeout_fences_late_acquisition_and_keeps_worker_alive(self):
        entered = threading.Event()
        unblock = threading.Event()
        guard = FakeGuard()
        def acquire():
            entered.set()
            unblock.wait(1)
            guard.bind_owner()
            return guard
        queue = GuardianOwnerThread(acquire_guard=acquire, handlers={"op": lambda: "bad"},
                                    startup_timeout=.05)
        with self.assertRaisesRegex(OwnerThreadError, "startup not confirmed"):
            queue.start()
        self.assertTrue(entered.is_set())
        self.assertEqual(queue.state, OwnerThreadState.FENCED)
        unblock.set()
        deadline = time.monotonic() + 1
        while not queue.worker_alive and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(queue.worker_alive)
        self.assertEqual(queue.state, OwnerThreadState.FENCED)
        self.assertEqual(guard.release_calls, 0)

    def test_thread_start_failure_is_fenced_without_claiming_worker_started(self):
        from unittest.mock import patch
        queue, _ = self.make()
        with patch("threading.Thread.start", side_effect=RuntimeError("start failed")):
            with self.assertRaisesRegex(OwnerThreadError, "could not start"):
                queue.start()
        self.assertEqual(queue.state, OwnerThreadState.FENCED)
        self.assertFalse(queue.worker_alive)


if __name__ == "__main__":
    unittest.main()
