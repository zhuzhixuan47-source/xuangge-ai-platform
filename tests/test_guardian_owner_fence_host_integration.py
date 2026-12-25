import threading
import unittest
from dataclasses import dataclass
from types import SimpleNamespace

from xg_platform.guardian_owner_fence import GuardianOwnerThreadFence, GuardianOwnerFenceState
from xg_platform.guardian_service_host import (
    GuardianListenerState, GuardianServiceHost, GuardianServiceHostState,
)


@dataclass(frozen=True)
class _Record:
    owner_generation: int = 1
    owner_instance_id: str = "a" * 32
    guardian_instance_id: str = "b" * 32


@dataclass(frozen=True)
class _Generation:
    record: _Record = _Record()


class _Guard:
    def __init__(self, events):
        self.events = events
        self.owner_thread = threading.get_ident()
        self.released = False

    def assert_owned_by_current_thread(self):
        if threading.get_ident() != self.owner_thread or self.released:
            raise RuntimeError("owner thread mismatch")
        self.events.append("owner_assert")

    def release(self):
        self.assert_owned_by_current_thread()
        self.events.append("mutex_release")
        self.released = True


class _Supervisor:
    quarantine_fenced = False

    def __init__(self, events):
        self.events = events

    def start(self):
        self.events.append("recovery_start")
        return SimpleNamespace(accepting_requests=True)

    def retry_reconciliation(self):
        self.events.append("recovery_retry")
        return SimpleNamespace(accepting_requests=True)

    def stop_accepting(self):
        self.events.append("recovery_stop")

    def latch_quarantine_failure(self, reason):
        self.events.append("quarantine_latch")

    def clear_quarantine_fence_after_audit(self, audit_record_id):
        self.events.append("quarantine_clear")


class _Listener:
    def __init__(self, events):
        self.events = events
        self.active = False

    @property
    def state(self):
        return GuardianListenerState.ACCEPTING if self.active else GuardianListenerState.STOPPED

    @property
    def accepting(self):
        return self.active

    @property
    def in_flight_connections(self):
        return 0

    def start(self, guardian_instance_id, owner_generation):
        self.events.append(("listener_start", guardian_instance_id, owner_generation))
        self.active = True

    def stop(self, timeout_seconds=5.0):
        self.events.append("listener_stop")
        self.active = False


class GuardianOwnerFenceHostIntegrationTests(unittest.TestCase):
    def test_host_ready_and_shutdown_are_fenced_by_owner_thread(self):
        events = []
        holder = {}

        def acquire_guard():
            guard = _Guard(events)
            holder["guard"] = guard
            events.append("mutex_acquire")
            return guard

        def acquire_generation(guard):
            self.assertIs(guard._guard, holder["guard"])
            events.append("tpm_sqlite_generation")
            return _Generation()

        def mark_release_intent(result):
            self.assertIsInstance(result, _Generation)
            events.append("release_intent")

        fence = GuardianOwnerThreadFence(
            acquire_guard=acquire_guard,
            acquire_generation=acquire_generation,
            mark_release_intent=mark_release_intent,
        )
        supervisor = _Supervisor(events)
        listener = _Listener(events)
        host = GuardianServiceHost(owner_fence=fence, supervisor=supervisor, listener=listener)

        ready = host.start()
        self.assertEqual(ready.state, GuardianServiceHostState.READY)
        self.assertTrue(ready.accepting_requests)
        self.assertEqual(fence.state, GuardianOwnerFenceState.OWNED)
        self.assertEqual(events[0], "mutex_acquire")
        self.assertLess(events.index("tpm_sqlite_generation"), events.index("recovery_start"))
        self.assertLess(events.index("recovery_start"),
                        next(i for i, item in enumerate(events) if isinstance(item, tuple) and item[0] == "listener_start"))

        stopped = host.stop()
        self.assertEqual(stopped.state, GuardianServiceHostState.STOPPED)
        self.assertEqual(fence.state, GuardianOwnerFenceState.STOPPED)
        self.assertLess(events.index("listener_stop"), events.index("release_intent"))
        self.assertLess(events.index("release_intent"), events.index("mutex_release"))
        self.assertTrue(holder["guard"].released)


if __name__ == "__main__":
    unittest.main()
