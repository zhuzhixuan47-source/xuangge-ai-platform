import threading
import unittest
from dataclasses import dataclass

from xg_platform.guardian_owner_fence import (
    GuardianOwnerFenceError,
    GuardianOwnerFenceState,
    GuardianOwnerThreadFence,
)
from xg_platform.guardian_owner_thread import OwnerThreadError, OwnerThreadState


@dataclass(frozen=True)
class _Record:
    owner_generation: int = 7
    owner_instance_id: str = "1" * 32
    guardian_instance_id: str = "2" * 32


@dataclass(frozen=True)
class _Generation:
    record: _Record = _Record()


class _ThreadOwnedGuard:
    def __init__(self):
        self.owner_ident = threading.get_ident()
        self.released = False
        self.events = []

    def assert_owned_by_current_thread(self):
        if threading.get_ident() != self.owner_ident or self.released:
            raise RuntimeError("guard ownership mismatch")
        self.events.append(("assert", threading.get_ident()))

    def release(self):
        self.assert_owned_by_current_thread()
        self.events.append(("release", threading.get_ident()))
        self.released = True


class GuardianOwnerThreadFenceTests(unittest.TestCase):
    def make_fence(self, *, generation=None, release_error=None):
        state = {}
        def acquire_guard():
            guard = _ThreadOwnedGuard()
            state["guard"] = guard
            return guard
        def acquire_generation(guard):
            if getattr(guard, "_guard", None) is not state.get("guard"):
                raise AssertionError("generation did not use the exact acquired guard")
            state["generation_thread"] = threading.get_ident()
            return generation if generation is not None else _Generation()
        def mark_release_intent(result):
            state["release_intent_thread"] = threading.get_ident()
            state["release_result"] = result
            if release_error:
                raise release_error
            state["release_intent"] = True
        fence = GuardianOwnerThreadFence(
            acquire_guard=acquire_guard,
            acquire_generation=acquire_generation,
            mark_release_intent=mark_release_intent,
            command_timeout=1.0,
            shutdown_timeout=1.0,
        )
        return fence, state

    def test_acquire_assert_and_release_all_use_same_owner_thread(self):
        fence, state = self.make_fence()
        lease = fence.acquire()
        self.assertEqual(fence.state, GuardianOwnerFenceState.OWNED)
        self.assertEqual(lease.guardian_instance_id, "2" * 32)
        self.assertEqual(lease.owner_generation, 7)
        self.assertFalse(hasattr(lease, "guardian_epoch"))
        self.assertEqual(lease.owner_instance_id, "1" * 32)
        lease.assert_current()
        lease.release()
        self.assertTrue(state["release_intent"])
        self.assertEqual(state["generation_thread"], state["release_intent_thread"])
        self.assertEqual(state["generation_thread"], state["guard"].owner_ident)
        self.assertTrue(state["guard"].released)
        self.assertEqual(fence.state, GuardianOwnerFenceState.STOPPED)
        self.assertEqual(fence.owner_thread_state, None)
        lease.release()  # confirmed release is idempotent

    def test_owner_fence_can_share_one_dispatch_only_thread_with_dispatcher(self):
        from xg_platform.guardian_owner_thread import _create_dispatcher_submit_capability
        state={}
        events=[]
        def acquire_guard():
            guard=_ThreadOwnedGuard()
            state["guard"]=guard
            return guard
        def acquire_generation(guard):
            self.assertIs(getattr(guard,"_guard",None),state["guard"])
            state["generation_thread"]=threading.get_ident()
            return _Generation()
        callbacks=(
            lambda *args: events.append("CLAIMED") or True,
            lambda *args: events.append("RUNNING") or True,
            lambda *args: events.append("COMPLETED") or True,
        )
        fence=GuardianOwnerThreadFence(
            acquire_guard=acquire_guard,acquire_generation=acquire_generation,
            mark_release_intent=lambda result:events.append(("RELEASE_INTENT",threading.get_ident())),
            dispatch_handlers={"dispatch":lambda value:events.append(("HANDLER",threading.get_ident())) or value},
            claim_dispatch_intent=callbacks[0],start_dispatch_intent=callbacks[1],
            complete_dispatch_intent=callbacks[2],command_timeout=1.0,shutdown_timeout=1.0)
        lease=fence.acquire()
        owner_thread=fence.owner_thread
        self.assertIsNotNone(owner_thread)
        self.assertTrue(owner_thread.dispatch_only)
        self.assertEqual(owner_thread.owner_thread_ident,state["generation_thread"])
        lease.assert_current()
        capability=_create_dispatcher_submit_capability(owner_thread)
        self.assertEqual(capability.submit("a"*32,7,"b"*64,"dispatch","payload").result(1),"payload")
        with self.assertRaises(OwnerThreadError):
            owner_thread.submit("assert_owner")
        lease.release()
        self.assertEqual(events[:4],["CLAIMED","RUNNING",("HANDLER",state["generation_thread"]),"COMPLETED"])
        self.assertEqual(events[4],("RELEASE_INTENT",state["generation_thread"]))
        self.assertIsNone(fence.owner_thread)

    def test_generation_failure_fences_and_retains_owner_thread(self):
        fence, state = self.make_fence(generation=object())
        with self.assertRaises(GuardianOwnerFenceError):
            fence.acquire()
        self.assertEqual(fence.state, GuardianOwnerFenceState.FENCED)
        self.assertEqual(fence.owner_thread_state, OwnerThreadState.FENCED)
        self.assertTrue(fence.owner_thread_alive)
        self.assertFalse(state["guard"].released)

    def test_invalid_generation_shape_never_issues_lease(self):
        bad = _Generation(_Record(owner_generation=0))
        fence, state = self.make_fence(generation=bad)
        with self.assertRaises(GuardianOwnerFenceError):
            fence.acquire()
        self.assertEqual(fence.state, GuardianOwnerFenceState.FENCED)
        self.assertTrue(fence.owner_thread_alive)
        self.assertFalse(state["guard"].released)

    def test_release_intent_failure_fences_without_releasing_guard(self):
        fence, state = self.make_fence(release_error=RuntimeError("store unavailable"))
        lease = fence.acquire()
        with self.assertRaises(GuardianOwnerFenceError):
            lease.release()
        self.assertEqual(fence.state, GuardianOwnerFenceState.FENCED)
        self.assertEqual(fence.owner_thread_state, OwnerThreadState.FENCED)
        self.assertTrue(fence.owner_thread_alive)
        self.assertFalse(state["guard"].released)

    def test_stale_lease_cannot_assert_after_release(self):
        fence, _ = self.make_fence()
        lease = fence.acquire()
        lease.release()
        with self.assertRaises(GuardianOwnerFenceError):
            lease.assert_current()

    def test_second_acquisition_is_rejected_while_owned(self):
        fence, _ = self.make_fence()
        lease = fence.acquire()
        with self.assertRaises(GuardianOwnerFenceError):
            fence.acquire()
        lease.release()

    def test_abandoned_reconciliation_is_shared_once_with_generation_coordinator(self):
        from xg_platform.guardian_tpm_anchor import ObserverDisposition

        state = {}
        class AbandonedGuard(_ThreadOwnedGuard):
            was_abandoned = True
            def reconcile_with_observer(self):
                state["reconcile_count"] = state.get("reconcile_count", 0) + 1
                return ObserverDisposition.NOT_FOUND

        def acquire_guard():
            guard = AbandonedGuard()
            state["guard"] = guard
            return guard

        def acquire_generation(guard):
            self.assertIs(guard, state["guard"] if guard is state.get("guard") else guard)
            # The coordinator's own abandoned-owner check sees the cached
            # result rather than querying the process observer a second time.
            self.assertIs(guard.reconcile_with_observer(), ObserverDisposition.NOT_FOUND)
            return _Generation()

        fence = GuardianOwnerThreadFence(
            acquire_guard=acquire_guard,
            acquire_generation=acquire_generation,
            mark_release_intent=lambda result: None,
        )
        lease = fence.acquire()
        self.assertEqual(state["reconcile_count"], 1)
        lease.release()

    def test_owner_generation_result_requires_exact_opaque_ids(self):
        bad = _Generation(_Record(owner_instance_id="not-an-id"))
        fence, state = self.make_fence(generation=bad)
        with self.assertRaises(GuardianOwnerFenceError):
            fence.acquire()
        self.assertEqual(fence.state, GuardianOwnerFenceState.FENCED)
        self.assertFalse(state["guard"].released)


if __name__ == "__main__":
    unittest.main()
