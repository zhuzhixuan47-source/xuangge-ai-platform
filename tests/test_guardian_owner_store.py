from __future__ import annotations

import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from contextlib import closing
from pathlib import Path

from xg_platform.guardian_owner_store import (
    AnchorBinding, GuardianOwnerCommitUncertain, GuardianOwnerStore,
    GuardianOwnerStoreError,
)


class GuardianOwnerStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "owner.sqlite3"
        self.store = GuardianOwnerStore(self.path)
        self.binding = AnchorBinding(
            tpm_identity_sha256="1" * 64,
            nv_index_handle=0x01800001,
            nv_name_hex="000b" + "2" * 64,
            nv_public_area_sha256="3" * 64,
            nv_attributes_sha256="4" * 64,
            provisioning_id="5" * 32,
        )

    def provision(self):
        self.assertTrue(self.store.record_provisioned_binding(self.binding))
        self.assertEqual(self.store.get_owner_record().state, "UNOWNED")

    def commit(self, *, expected=0, prior_counter=0, new_counter=1,
               prior_owner=None, owner="a" * 32, guardian="b" * 32):
        return self.store.commit_new_owner(
            binding=self.binding, expected_db_generation=expected,
            prior_anchor_counter=prior_counter, new_anchor_counter=new_counter,
            expected_prior_owner_instance_id=prior_owner,
            owner_instance_id=owner, guardian_instance_id=guardian,
            pid=1001, process_creation_filetime=132456789012345678,
            before_commit=lambda: None,
        )

    def test_migration_is_idempotent_and_does_not_change_database_user_version(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA user_version=3")
            db.commit()
        GuardianOwnerStore(self.path)
        GuardianOwnerStore(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM xg_schema_migrations WHERE component='guardian_owner_store'").fetchone()[0], 2)

    def test_schema_migration_checksum_mismatch_fails_closed(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE xg_schema_migrations SET checksum=? WHERE component='guardian_owner_store'", ("f" * 64,))
            db.commit()
        with self.assertRaisesRegex(GuardianOwnerStoreError, "checksum mismatch"):
            GuardianOwnerStore(self.path)

    def test_v2_owner_epoch_columns_migrate_to_owner_generation_without_value_change(self):
        self.provision()
        first = self.commit()
        self.store.mark_release_intent(owner_generation=1, owner_instance_id="a"*32)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("ALTER TABLE guardian_owner_instances RENAME COLUMN owner_generation TO guardian_epoch")
            db.execute("ALTER TABLE guardian_owner_state RENAME COLUMN owner_generation TO guardian_epoch")
            db.execute("DELETE FROM xg_schema_migrations WHERE component='guardian_owner_store' AND version=3")
            db.commit()
        migrated = GuardianOwnerStore(self.path)
        record = migrated.get_owner_record()
        self.assertEqual(record.owner_generation, first.owner_generation)
        self.assertEqual(record.owner_instance_id, first.owner_instance_id)
        with closing(sqlite3.connect(self.path)) as db:
            state_columns = {row[1] for row in db.execute("PRAGMA table_info(guardian_owner_state)")}
            history_columns = {row[1] for row in db.execute("PRAGMA table_info(guardian_owner_instances)")}
            self.assertIn("owner_generation", state_columns)
            self.assertNotIn("guardian_epoch", state_columns)
            self.assertIn("owner_generation", history_columns)
            self.assertNotIn("guardian_epoch", history_columns)
            self.assertEqual(db.execute("SELECT owner_generation FROM guardian_owner_instances WHERE owner_instance_id=?", ("a"*32,)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT version FROM xg_schema_migrations WHERE component='guardian_owner_store' ORDER BY version").fetchall(), [(2,), (3,)])

    def test_partial_owner_generation_column_migration_fails_closed(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("ALTER TABLE guardian_owner_state RENAME COLUMN owner_generation TO guardian_epoch")
            db.commit()
        with self.assertRaisesRegex(GuardianOwnerStoreError, "partial or inconsistent"):
            GuardianOwnerStore(self.path)

    def test_provisioned_binding_is_persisted_once_and_immutable(self):
        self.assertTrue(self.store.record_provisioned_binding(self.binding))
        self.assertFalse(self.store.record_provisioned_binding(self.binding))
        changed = AnchorBinding(**{**self.binding.__dict__, "nv_index_handle": 0x01800002})
        with self.assertRaisesRegex(GuardianOwnerStoreError, "immutable"):
            self.store.record_provisioned_binding(changed)

    def test_anchor_binding_is_immutable_against_direct_sql_update_and_delete(self):
        self.provision()
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE guardian_anchor_binding SET tpm_identity_sha256=?", ("9" * 64,))
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM guardian_anchor_binding WHERE singleton_id=1")
            row = db.execute("SELECT tpm_identity_sha256 FROM guardian_anchor_binding WHERE singleton_id=1").fetchone()
            self.assertEqual(row[0], self.binding.tpm_identity_sha256)

    def test_v1_store_migrates_forward_and_installs_binding_immutability_triggers(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("INSERT INTO xg_schema_migrations(component,version,checksum,applied_at) VALUES(?,?,?,?)",
                       ("guardian_owner_store", 1, "17eaf7dcc97ec86fc071b5e2347e74d397a6379f489adb961376db26e55342d4", "test"))
            db.commit()
        GuardianOwnerStore(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            versions = db.execute("SELECT version FROM xg_schema_migrations WHERE component='guardian_owner_store' ORDER BY version").fetchall()
            self.assertEqual(versions, [(1,), (2,), (3,)])

    def test_v1_legacy_layout_migrates_both_columns_and_preserves_distinct_values(self):
        self.provision()
        self.commit()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE guardian_owner_state SET owner_generation=42 WHERE singleton_id=1")
            db.execute(
                "INSERT INTO guardian_owner_instances(owner_instance_id,owner_generation,guardian_instance_id,created_at) VALUES(?,?,?,?)",
                ("c"*32, 31, "d"*32, "legacy-test"),
            )
            db.execute("ALTER TABLE guardian_owner_instances RENAME COLUMN owner_generation TO guardian_epoch")
            db.execute("ALTER TABLE guardian_owner_state RENAME COLUMN owner_generation TO guardian_epoch")
            db.execute("DELETE FROM xg_schema_migrations WHERE component='guardian_owner_store'")
            db.execute(
                "INSERT INTO xg_schema_migrations(component,version,checksum,applied_at) VALUES(?,?,?,?)",
                ("guardian_owner_store", 1, "17eaf7dcc97ec86fc071b5e2347e74d397a6379f489adb961376db26e55342d4", "legacy-v1"),
            )
            db.commit()
        migrated = GuardianOwnerStore(self.path)
        self.assertEqual(migrated.get_owner_record().owner_generation, 42)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT owner_generation FROM guardian_owner_instances WHERE owner_instance_id=?", ("c"*32,)).fetchone()[0], 31)
            self.assertEqual(db.execute("SELECT version FROM xg_schema_migrations WHERE component='guardian_owner_store' ORDER BY version").fetchall(), [(1,), (2,), (3,)])

    def test_interrupted_second_column_rename_rolls_back_first_rename(self):
        self.provision()
        self.commit()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("ALTER TABLE guardian_owner_instances RENAME COLUMN owner_generation TO guardian_epoch")
            db.execute("ALTER TABLE guardian_owner_state RENAME COLUMN owner_generation TO guardian_epoch")
            db.execute("DELETE FROM xg_schema_migrations WHERE component='guardian_owner_store' AND version=3")
            db.commit()

        def interrupt_after_first_rename(db, *, migration_recorded):
            db.execute("ALTER TABLE guardian_owner_instances RENAME COLUMN guardian_epoch TO owner_generation")
            raise RuntimeError("injected migration interruption")

        with patch.object(GuardianOwnerStore, "_migrate_owner_generation_columns", side_effect=interrupt_after_first_rename):
            with self.assertRaisesRegex(RuntimeError, "injected migration interruption"):
                GuardianOwnerStore(self.path)
        with closing(sqlite3.connect(self.path)) as db:
            state_columns = {row[1] for row in db.execute("PRAGMA table_info(guardian_owner_state)")}
            history_columns = {row[1] for row in db.execute("PRAGMA table_info(guardian_owner_instances)")}
            self.assertIn("guardian_epoch", state_columns)
            self.assertNotIn("owner_generation", state_columns)
            self.assertIn("guardian_epoch", history_columns)
            self.assertNotIn("owner_generation", history_columns)
            self.assertEqual(db.execute("SELECT version FROM xg_schema_migrations WHERE component='guardian_owner_store' ORDER BY version").fetchall(), [(2,)])
        recovered = GuardianOwnerStore(self.path)
        self.assertEqual(recovered.get_owner_record().owner_generation, 1)

    def test_initial_counter_must_be_zero_and_never_auto_provisions(self):
        with self.assertRaisesRegex(GuardianOwnerStoreError, "zero-valued"):
            self.store.record_provisioned_binding(self.binding, initial_counter=7)
        self.assertIsNone(self.store.get_binding())

    def test_binding_validation_rejects_bad_nv_handle_and_name(self):
        bad = AnchorBinding(**{**self.binding.__dict__, "nv_index_handle": 0x01000000 - 1})
        with self.assertRaises(ValueError):
            bad.validate()
        bad_name = AnchorBinding(**{**self.binding.__dict__, "nv_name_hex": "ab" * 34})
        with self.assertRaises(ValueError):
            bad_name.validate()
        bad_alg = AnchorBinding(**{**self.binding.__dict__, "nv_name_hex": "000c" + "2" * 64})
        with self.assertRaises(ValueError):
            bad_alg.validate()

    def test_first_owner_commit_requires_matching_binding_and_exact_increment(self):
        self.provision()
        with self.assertRaisesRegex(GuardianOwnerStoreError, "binding missing or changed"):
            self.store.commit_new_owner(binding=AnchorBinding(**{**self.binding.__dict__, "tpm_identity_sha256": "9" * 64}),
                expected_db_generation=0, prior_anchor_counter=0, new_anchor_counter=1,
                expected_prior_owner_instance_id=None, owner_instance_id="a"*32,
                guardian_instance_id="b"*32, pid=1, process_creation_filetime=1, before_commit=lambda: None)
        with self.assertRaisesRegex(GuardianOwnerStoreError, "exactly one"):
            self.commit(new_counter=2)
        self.assertEqual(self.store.get_owner_record().state, "UNOWNED")

    def test_first_owner_commit_binds_anchor_and_process_identity(self):
        self.provision()
        record = self.commit()
        self.assertEqual(record.owner_generation, 1)
        self.assertEqual(record.owner_instance_id, "a" * 32)
        self.assertEqual(record.pid, 1001)
        self.assertEqual(record.process_creation_filetime, 132456789012345678)
        self.assertEqual(record.state, "ACTIVE")

    def test_sqlite_rollback_epoch_lower_than_tpm_is_accepted_without_reuse(self):
        self.provision()
        first = self.commit()
        self.store.mark_release_intent(owner_generation=1, owner_instance_id="a"*32)
        # The durable DB is at epoch 1 while the TPM has advanced to 5 after
        # a simulated rollback/previous abandoned increments. New epoch 6 is safe.
        second = self.commit(expected=1, prior_counter=5, new_counter=6,
                             prior_owner="a"*32, owner="c"*32, guardian="d"*32)
        self.assertGreater(second.owner_generation, first.owner_generation)

    def test_sqlite_epoch_ahead_of_anchor_is_rejected(self):
        self.provision()
        with self.assertRaisesRegex(GuardianOwnerStoreError, "inconsistent"):
            self.commit(expected=2, prior_counter=1, new_counter=2)

    def test_missing_owner_row_is_not_reconstructed(self):
        self.provision()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DELETE FROM guardian_owner_state")
            db.commit()
        with self.assertRaisesRegex(GuardianOwnerStoreError, "state missing"):
            self.commit()

    def test_stale_owner_cas_is_rejected(self):
        self.provision()
        self.commit()
        with self.assertRaisesRegex(GuardianOwnerStoreError, "CAS rejected"):
            self.commit(expected=0, prior_counter=1, new_counter=2)

    def test_release_intent_requires_exact_active_epoch_and_owner(self):
        self.provision(); self.commit()
        with self.assertRaisesRegex(GuardianOwnerStoreError, "CAS rejected"):
            self.store.mark_release_intent(owner_generation=2, owner_instance_id="a"*32)
        self.store.mark_release_intent(owner_generation=1, owner_instance_id="a"*32)
        self.assertEqual(self.store.get_owner_record().state, "RELEASE_INTENT")

    def test_quarantine_before_commit_failure_rolls_back_cas(self):
        self.provision(); self.commit()
        before = self.store.get_owner_record()
        with self.assertRaisesRegex(RuntimeError, "mutex lost"):
            self.store.mark_quarantined(
                owner_generation=1, owner_instance_id="a"*32,
                before_commit=lambda: (_ for _ in ()).throw(RuntimeError("mutex lost")),
            )
        after = self.store.get_owner_record()
        self.assertEqual(after, before)

    def test_quarantine_callback_runs_in_transaction_after_cas_before_real_commit(self):
        self.provision(); self.commit()
        trace=[]; connections=[]; original_connect=self.store._connect
        def traced_connect():
            db=original_connect(); db.set_trace_callback(trace.append); connections.append(db); return db
        self.store._connect=traced_connect
        callback_observation=[]
        def before_commit():
            db=connections[-1]
            callback_observation.append((db.in_transaction, trace[-1].strip().upper()))
        self.store.mark_quarantined(owner_generation=1, owner_instance_id="a"*32,
                                    before_commit=before_commit)
        self.store._connect=original_connect
        self.assertEqual(len(callback_observation),1)
        self.assertTrue(callback_observation[0][0])
        self.assertTrue(callback_observation[0][1].startswith("UPDATE GUARDIAN_OWNER_STATE SET STATE='QUARANTINED'"))
        commit_index=next(i for i,x in enumerate(trace) if x.strip().upper()=="COMMIT")
        self.assertGreater(commit_index,0)
        self.assertTrue(any(x.strip().upper().startswith("UPDATE GUARDIAN_OWNER_STATE SET STATE='QUARANTINED'") for x in trace[:commit_index]))
        self.assertEqual(self.store.get_owner_record().state,"QUARANTINED")

    def test_quarantined_owner_cannot_be_overwritten(self):
        self.provision(); self.commit()
        self.store.mark_quarantined(owner_generation=1, owner_instance_id="a"*32, before_commit=lambda: None)
        with self.assertRaisesRegex(GuardianOwnerStoreError, "quarantined"):
            self.commit(expected=1, prior_counter=1, new_counter=2,
                        prior_owner="a"*32, owner="c"*32)

    def test_sqlite_write_failure_after_tpm_increment_allows_safe_skip(self):
        self.provision()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER reject_owner_update BEFORE UPDATE ON guardian_owner_state BEGIN SELECT RAISE(ABORT,'injected write failure'); END")
            db.commit()
        with self.assertRaises(GuardianOwnerCommitUncertain):
            self.commit()
        self.assertEqual(self.store.get_owner_record().owner_generation, 0)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TRIGGER reject_owner_update")
            db.commit()
        # TPM counter advanced to 1 but SQLite did not commit; next increment to 2.
        recovered = self.commit(prior_counter=1, new_counter=2)
        self.assertEqual(recovered.owner_generation, 2)

    def test_owner_instance_history_is_append_only(self):
        self.provision(); self.commit()
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE guardian_owner_instances SET owner_generation=99")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("DELETE FROM guardian_owner_instances")

    def test_unique_owner_instance_prevents_reuse(self):
        self.provision(); self.commit()
        self.store.mark_release_intent(owner_generation=1, owner_instance_id="a"*32)
        with self.assertRaises(GuardianOwnerCommitUncertain):
            self.commit(expected=1, prior_counter=1, new_counter=2,
                        prior_owner="a"*32, owner="a"*32, guardian="d"*32)
        self.assertEqual(self.store.get_owner_record().owner_generation, 1)
        self.assertEqual(self.store.get_owner_record().state, "RELEASE_INTENT")


if __name__ == "__main__":
    unittest.main()
