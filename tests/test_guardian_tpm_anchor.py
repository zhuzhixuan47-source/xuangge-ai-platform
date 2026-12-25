from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from xg_platform.guardian_owner_store import AnchorBinding, GuardianOwnerStore
from xg_platform.guardian_tpm_anchor import (
    AnchorCommitUncertain,
    AnchorQuarantined,
    ObserverDisposition,
    PriorOwnerIdentityUnknown,
    PriorOwnerStillAlive,
    TpmOwnerGenerationCoordinator,
)


class FakeMutexGuard:
    def __init__(self):
        self.owned = True
        self.assertions = 0

    def assert_owned_by_current_thread(self):
        self.assertions += 1
        if not self.owned:
            raise RuntimeError("mutex not owned by current thread")


class FakeTpm:
    def __init__(self, binding):
        self.binding = binding
        self.counter = 0
        self.increment_calls = 0
        self.read_calls = 0
        self.fail_read_at = None
        self.change_binding_after_increment = False
        self.increment_delta = 1
        self.return_increment_value = None
        self.fail_increment = False

    def read_binding(self):
        if self.change_binding_after_increment and self.increment_calls:
            return AnchorBinding(
                self.binding.tpm_identity_sha256, self.binding.nv_index_handle,
                self.binding.nv_name_hex, "f" * 64,
                self.binding.nv_attributes_sha256, self.binding.provisioning_id)
        return self.binding

    def read_counter(self):
        self.read_calls += 1
        if self.fail_read_at == self.read_calls:
            raise OSError("synthetic NV_Read failure")
        return self.counter

    def increment(self):
        self.increment_calls += 1
        if self.fail_increment:
            raise OSError("synthetic NV_Increment failure")
        self.counter += self.increment_delta
        return self.return_increment_value


class FakeObserver:
    def __init__(self, disposition=ObserverDisposition.NOT_FOUND):
        self.disposition = disposition
        self.calls = []

    def query(self, **kwargs):
        self.calls.append(kwargs)
        return self.disposition


class TpmOwnerGenerationCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "owner.sqlite3"
        self.store = GuardianOwnerStore(self.db)
        self.binding = AnchorBinding(
            tpm_identity_sha256="a" * 64,
            nv_index_handle=0x01000001,
            nv_name_hex="000b" + "b" * 64,
            nv_public_area_sha256="c" * 64,
            nv_attributes_sha256="d" * 64,
            provisioning_id="e" * 32,
        )
        self.store.record_provisioned_binding(self.binding, initial_counter=0)
        self.mutex = FakeMutexGuard()
        self.tpm = FakeTpm(self.binding)
        self.observer = FakeObserver()
        self.coordinator = TpmOwnerGenerationCoordinator(
            store=self.store, tpm=self.tpm, mutex_guard=self.mutex,
            process_observer=self.observer)

    def tearDown(self):
        self.tmp.cleanup()

    def acquire(self, **kwargs):
        values = dict(owner_instance_id="1" * 32,
                      guardian_instance_id="2" * 32,
                      pid=100, process_creation_filetime=123456)
        values.update(kwargs)
        return self.coordinator.acquire_generation(**values)

    def test_first_generation_uses_verified_tpm_increment_and_returns_no_lease(self):
        result = self.acquire()
        self.assertEqual((result.prior_anchor_counter, result.new_anchor_counter), (0, 1))
        self.assertEqual(result.record.owner_generation, 1)
        self.assertEqual(self.store.get_owner_record(), result.record)
        self.assertEqual(self.tpm.read_calls, 2)
        self.assertEqual(self.tpm.increment_calls, 1)
        self.assertFalse(hasattr(result, "lease"))

    def test_mutex_must_be_owned_before_any_tpm_access(self):
        self.mutex.owned = False
        with self.assertRaisesRegex(RuntimeError, "mutex not owned"):
            self.acquire()
        self.assertEqual(self.tpm.read_calls, 0)
        self.assertEqual(self.tpm.increment_calls, 0)

    def test_tpm_binding_mismatch_fails_closed_without_increment(self):
        self.tpm.binding = AnchorBinding(
            "f" * 64, self.binding.nv_index_handle, self.binding.nv_name_hex,
            self.binding.nv_public_area_sha256, self.binding.nv_attributes_sha256,
            self.binding.provisioning_id)
        with self.assertRaises(AnchorQuarantined):
            self.acquire()
        self.assertEqual(self.tpm.increment_calls, 0)

    def test_sqlite_epoch_ahead_of_tpm_quarantines(self):
        db = sqlite3.connect(self.db)
        try:
            db.execute("UPDATE guardian_owner_state SET owner_generation=2 WHERE singleton_id=1")
            db.commit()
        finally:
            db.close()
        with self.assertRaises(AnchorQuarantined):
            self.acquire()
        self.assertEqual(self.tpm.increment_calls, 0)

    def test_increment_must_be_acknowledgement_only(self):
        self.tpm.return_increment_value = 1
        with self.assertRaises(AnchorQuarantined):
            self.acquire()
        self.assertIsNone(self.store.get_owner_record().owner_instance_id)

    def test_counter_must_advance_exactly_one(self):
        self.tpm.increment_delta = 2
        with self.assertRaises(AnchorQuarantined):
            self.acquire()
        self.assertIsNone(self.store.get_owner_record().owner_instance_id)

    def test_post_increment_read_failure_never_commits_owner(self):
        self.tpm.fail_read_at = 2
        with self.assertRaises(AnchorQuarantined):
            self.acquire()
        self.assertIsNone(self.store.get_owner_record().owner_instance_id)

    def test_binding_change_during_increment_never_commits_owner(self):
        self.tpm.change_binding_after_increment = True
        with self.assertRaises(AnchorQuarantined):
            self.acquire()
        self.assertIsNone(self.store.get_owner_record().owner_instance_id)

    def test_mutex_is_rechecked_before_increment_and_before_commit(self):
        result = self.acquire()
        self.assertEqual(result.new_anchor_counter, 1)
        self.assertEqual(self.mutex.assertions, 4)
        self.assertEqual(self.tpm.increment_calls, 1)

    def test_mutex_loss_after_increment_blocks_sqlite_commit(self):
        class DropBeforeCommit(FakeMutexGuard):
            def assert_owned_by_current_thread(inner):
                if inner.assertions == 2:
                    inner.owned = False
                super(DropBeforeCommit, inner).assert_owned_by_current_thread()
        guard = DropBeforeCommit()
        coordinator = TpmOwnerGenerationCoordinator(
            store=self.store, tpm=self.tpm, mutex_guard=guard,
            process_observer=self.observer)
        with self.assertRaises(AnchorQuarantined):
            coordinator.acquire_generation(owner_instance_id="1"*32,
                guardian_instance_id="2"*32,pid=100,process_creation_filetime=123456)
        self.assertEqual(self.tpm.counter, 1)
        self.assertIsNone(self.store.get_owner_record().owner_instance_id)

    def test_mutex_loss_after_last_coordinator_check_before_sqlite_commit_rolls_back(self):
        original = self.store.commit_new_owner
        def drop_mutex_then_commit(**kwargs):
            # Runs after the Coordinator's third check and before Store's
            # transaction; the Store callback must re-check at COMMIT point.
            self.mutex.owned = False
            return original(**kwargs)
        self.store.commit_new_owner = drop_mutex_then_commit
        result = None
        with self.assertRaisesRegex(AnchorQuarantined, "quarantine_persistence=NOT_APPLICABLE_NO_PRIOR_OWNER"):
            result = self.acquire()
        self.store.commit_new_owner = original
        self.assertIsNone(result)  # No OwnerGenerationResult escaped the failed COMMIT gate.
        self.assertEqual(self.mutex.assertions, 4)
        self.assertEqual(self.tpm.counter, 1)  # TPM increment is irreversible; DB generation is not committed.
        self.assertEqual(self.store.get_owner_record().state, "UNOWNED")
        self.assertIsNone(self.store.get_owner_record().owner_instance_id)
        db = sqlite3.connect(self.db)
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guardian_owner_instances").fetchone()[0], 0)
        finally:
            db.close()
        self.assertFalse(hasattr(self, "lease"))

    def test_quarantine_mutex_loss_after_check_before_commit_rolls_back_and_never_reports_persisted(self):
        self.acquire()
        before = self.store.get_owner_record()
        original = self.store.mark_quarantined
        def drop_mutex_then_quarantine(**kwargs):
            callback = kwargs["before_commit"]
            def lose_mutex_at_commit():
                self.mutex.owned = False
                callback()
            kwargs["before_commit"] = lose_mutex_at_commit
            return original(**kwargs)
        self.store.mark_quarantined = drop_mutex_then_quarantine
        self.tpm.fail_increment = True
        with self.assertRaisesRegex(AnchorQuarantined, "quarantine_persistence=NOT_PERSISTED:RuntimeError") as caught:
            self.acquire(owner_instance_id="3"*32, guardian_instance_id="4"*32, pid=200)
        self.store.mark_quarantined = original
        self.assertTrue(getattr(caught.exception, "quarantine_persistence_failed", False))
        self.assertEqual(self.store.get_owner_record(), before)
        self.assertTrue(str(caught.exception).endswith("quarantine_persistence=NOT_PERSISTED:RuntimeError"))
        self.assertFalse(hasattr(caught.exception, "result"))
        self.assertFalse(hasattr(self.coordinator, "lease"))

    def test_quarantine_persistence_failure_is_reported_not_swallowed(self):
        self.acquire()
        self.tpm.fail_increment = True
        original = self.store.mark_quarantined
        def fail_quarantine(**kwargs):
            raise OSError("synthetic quarantine disk failure")
        self.store.mark_quarantined = fail_quarantine
        with self.assertRaisesRegex(AnchorQuarantined, "quarantine_persistence=NOT_PERSISTED:OSError"):
            self.acquire(owner_instance_id="3"*32, guardian_instance_id="4"*32, pid=200)
        self.store.mark_quarantined = original
        self.assertEqual(self.store.get_owner_record().state, "ACTIVE")

    def test_prior_owner_match_blocks_before_increment(self):
        self.acquire()
        self.observer.disposition = ObserverDisposition.MATCH
        with self.assertRaises(PriorOwnerStillAlive):
            self.acquire(owner_instance_id="3"*32, guardian_instance_id="4"*32, pid=200)
        self.assertEqual(self.tpm.increment_calls, 1)
        self.assertEqual(len(self.observer.calls), 1)

    def test_unknown_prior_owner_identity_blocks_before_increment(self):
        self.acquire()
        self.observer.disposition = ObserverDisposition.UNKNOWN
        with self.assertRaises(PriorOwnerIdentityUnknown):
            self.acquire(owner_instance_id="3"*32, guardian_instance_id="4"*32, pid=200)
        self.assertEqual(self.tpm.increment_calls, 1)

    def test_pid_reused_or_not_found_allows_new_generation(self):
        self.acquire()
        self.observer.disposition = ObserverDisposition.PID_REUSED
        result = self.acquire(owner_instance_id="3"*32, guardian_instance_id="4"*32, pid=200)
        self.assertEqual(result.new_anchor_counter, 2)

    def test_db_epoch_behind_tpm_allows_safe_skip(self):
        self.tpm.counter = 5
        result = self.acquire()
        self.assertEqual(result.new_anchor_counter, 6)
        self.assertEqual(result.record.owner_generation, 6)

    def test_commit_uncertain_never_returns_generation_result(self):
        original = self.store.commit_new_owner
        def uncertain(**kwargs):
            from xg_platform.guardian_owner_store import GuardianOwnerCommitUncertain
            raise GuardianOwnerCommitUncertain("uncertain")
        self.store.commit_new_owner = uncertain
        with self.assertRaises(AnchorCommitUncertain):
            self.acquire()
        self.assertEqual(self.tpm.counter, 1)
        self.store.commit_new_owner = original

    def test_quarantined_prior_owner_cannot_be_replaced(self):
        self.acquire()
        prior = self.store.get_owner_record()
        self.store.mark_quarantined(owner_generation=prior.owner_generation,
                                    owner_instance_id=prior.owner_instance_id,
                                    before_commit=self.mutex.assert_owned_by_current_thread)
        with self.assertRaises(AnchorQuarantined):
            self.acquire(owner_instance_id="3"*32, guardian_instance_id="4"*32, pid=200)
        self.assertEqual(self.tpm.increment_calls, 1)


if __name__ == "__main__":
    unittest.main()
