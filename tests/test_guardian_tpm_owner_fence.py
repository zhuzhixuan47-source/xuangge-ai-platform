import threading
import unittest
from dataclasses import dataclass

from xg_platform.guardian_owner_fence import GuardianOwnerFenceError, GuardianOwnerFenceState
from xg_platform.guardian_tpm_owner_fence import build_tpm_guardian_owner_fence


@dataclass(frozen=True)
class _Record:
    owner_generation: int = 12
    owner_instance_id: str = "c" * 32
    guardian_instance_id: str = "d" * 32


@dataclass(frozen=True)
class _Result:
    record: _Record = _Record()


class _Guard:
    def __init__(self):
        self.owner_thread = threading.get_ident()
        self.released = False
        self.events = []

    def assert_owned_by_current_thread(self):
        if threading.get_ident() != self.owner_thread or self.released:
            raise RuntimeError("guard ownership mismatch")
        self.events.append(("assert", threading.get_ident()))

    def release(self):
        self.assert_owned_by_current_thread()
        self.events.append(("release", threading.get_ident()))
        self.released = True


class _Coordinator:
    def __init__(self, guard, events):
        self.guard = guard
        self.events = events

    def acquire_generation(self, **identity):
        if threading.get_ident() != self.guard.owner_thread:
            raise RuntimeError("TPM/SQLite coordinator ran outside owner thread")
        if identity != {
            "owner_instance_id": "c" * 32,
            "guardian_instance_id": "d" * 32,
            "pid": 4321,
            "process_creation_filetime": 987654321,
        }:
            raise ValueError("unexpected process identity")
        self.events.append(("generation", threading.get_ident(), self.guard))
        return _Result()


class _Store:
    def __init__(self, events):
        self.events = events

    def mark_release_intent(self, *, owner_generation, owner_instance_id):
        self.events.append(("release_intent", threading.get_ident(),
                            owner_generation, owner_instance_id))


class GuardianTpmOwnerFenceTests(unittest.TestCase):
    def test_tpm_coordinator_and_release_intent_run_on_same_owner_thread(self):
        events = []
        holder = {}

        def acquire_guard():
            guard = _Guard()
            holder["guard"] = guard
            events.append(("mutex_acquire", threading.get_ident()))
            return guard

        def coordinator_factory(guard):
            self.assertIs(guard._guard, holder["guard"])
            events.append(("coordinator_factory", threading.get_ident()))
            return _Coordinator(guard, events)

        def identity_provider():
            events.append(("identity_provider", threading.get_ident()))
            return {
                "owner_instance_id": "c" * 32,
                "guardian_instance_id": "d" * 32,
                "pid": 4321,
                "process_creation_filetime": 987654321,
            }

        store = _Store(events)
        fence = build_tpm_guardian_owner_fence(
            acquire_guard=acquire_guard,
            coordinator_factory=coordinator_factory,
            identity_provider=identity_provider,
            owner_store=store,
        )
        lease = fence.acquire()
        lease.assert_current()
        lease.release()

        generation = next(item for item in events if item[0] == "generation")
        release_intent = next(item for item in events if item[0] == "release_intent")
        release = next(item for item in holder["guard"].events if item[0] == "release")
        self.assertEqual(generation[1], holder["guard"].owner_thread)
        self.assertIs(generation[2]._guard, holder["guard"])
        self.assertEqual(release_intent[1], generation[1])
        self.assertEqual(release_intent[2:], (12, "c" * 32))
        self.assertEqual(release[1], generation[1])
        self.assertTrue(holder["guard"].released)
        self.assertEqual(fence.state, GuardianOwnerFenceState.STOPPED)

    def test_bad_identity_shape_fences_before_coordinator_runs(self):
        events = []
        holder = {}

        def acquire_guard():
            guard = _Guard()
            holder["guard"] = guard
            return guard

        fence = build_tpm_guardian_owner_fence(
            acquire_guard=acquire_guard,
            coordinator_factory=lambda guard: events.append("coordinator") or _Coordinator(guard, events),
            identity_provider=lambda: {"pid": 1},
            owner_store=_Store(events),
        )
        with self.assertRaises(GuardianOwnerFenceError):
            fence.acquire()
        self.assertNotIn("coordinator", events)
        self.assertEqual(fence.state, GuardianOwnerFenceState.FENCED)
        self.assertTrue(fence.owner_thread_alive)
        self.assertFalse(holder["guard"].released)

    def test_release_store_failure_never_releases_mutex(self):
        events = []
        holder = {}

        class BrokenStore:
            def mark_release_intent(self, **kwargs):
                raise OSError("ledger unavailable")

        def acquire_guard():
            guard = _Guard()
            holder["guard"] = guard
            return guard

        fence = build_tpm_guardian_owner_fence(
            acquire_guard=acquire_guard,
            coordinator_factory=lambda guard: _Coordinator(guard, events),
            identity_provider=lambda: {
                "owner_instance_id": "c" * 32,
                "guardian_instance_id": "d" * 32,
                "pid": 4321,
                "process_creation_filetime": 987654321,
            },
            owner_store=BrokenStore(),
        )
        lease = fence.acquire()
        with self.assertRaises(GuardianOwnerFenceError):
            lease.release()
        self.assertEqual(fence.state, GuardianOwnerFenceState.FENCED)
        self.assertTrue(fence.owner_thread_alive)
        self.assertFalse(holder["guard"].released)


if __name__ == "__main__":
    unittest.main()
