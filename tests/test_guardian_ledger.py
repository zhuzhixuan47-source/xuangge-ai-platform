import multiprocessing
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock
from xg_platform.guardian_ledger import (
    CapacityExceeded, DuplicateGuardianRequest, GuardianLedger, GuardianLedgerError,
    GuardianRequestState as S, InvalidOSErrorEvidence, OSAdapterEvidence,
)

REQ='a'*32; ARGS='1'*64; POLICY='2'*64; ADAPTER='test-win32-adapter'; KEY=b'K'*48

def _multi_prepare(path, request_id, queue, barrier=None):
    try:
        # Start all workers together so ledger open + prepare truly
        # race (this is what exposed the autocommit DDL init race).
        if barrier is not None: barrier.wait(timeout=60)
        ledger=GuardianLedger(path,max_active_requests=3)
        row,created=ledger.prepare(request_id=request_id,handler_id='echo',gateway_pid=4000,
            gateway_sid='S-1-5-80-111-222-333-444-555',arguments_sha256=ARGS,
            policy_fingerprint=POLICY)
        queue.put(('ok',created))
    except Exception as exc: queue.put(('error',type(exc).__name__,str(exc)))

class GuardianLedgerTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'guardian.sqlite3'
        self.ledger=GuardianLedger(self.path,max_active_requests=3,trusted_os_adapter_keys={ADAPTER:KEY})
    def prepare(self,request_id=REQ):
        return self.ledger.prepare(request_id=request_id,handler_id='echo',gateway_pid=4000,
            gateway_sid='S-1-5-80-111-222-333-444-555',arguments_sha256=ARGS,policy_fingerprint=POLICY)
    def evidence(self,request_id,kind,value='CLOSED',generation=None):
        return OSAdapterEvidence.sign(adapter_id=ADAPTER,request_id=request_id,
            recovery_generation=self.ledger.current_recovery_generation() if generation is None else generation,
            kind=kind,observed_value=value,key=KEY)
    def terminate_state(self,request_id=REQ):
        for a,b in ((S.PREPARED,S.CONTAINED),(S.CONTAINED,S.AUTHORIZED),(S.AUTHORIZED,S.STARTED),(S.STARTED,S.COMPLETING),(S.COMPLETING,S.TERMINATION_CONFIRMED)):
            self.ledger.transition(request_id,expected=a,target=b)
    def confirm_all(self,request_id=REQ):
        for resource in ('worker_terminated','pipe_closed','job_closed','worker_handles_closed'):
            self.ledger.confirm_resource_closed(request_id,resource,evidence=self.evidence(request_id,resource))
    def evidence_bundle(self,request_id=REQ):
        return {resource:self.evidence(request_id,resource) for resource in ('worker_terminated','pipe_closed','job_closed','worker_handles_closed')}

    def test_prepare_idempotent_and_conflicting_replay(self):
        first,created=self.prepare();self.assertTrue(created)
        again,created=self.prepare();self.assertFalse(created);self.assertEqual(first,again)
        with self.assertRaises(DuplicateGuardianRequest):
            self.ledger.prepare(request_id=REQ,handler_id='different',gateway_pid=4000,gateway_sid='S-1-5-80-111-222-333-444-555',arguments_sha256=ARGS,policy_fingerprint=POLICY)

    def test_early_resource_confirmation_rejected_even_with_valid_adapter_signature(self):
        self.prepare()
        for resource in ('worker_terminated','pipe_closed','job_closed','worker_handles_closed'):
            with self.subTest(resource=resource),self.assertRaises(GuardianLedgerError):
                self.ledger.confirm_resource_closed(REQ,resource,evidence=self.evidence(REQ,resource))
        row=self.ledger.get(REQ);self.assertFalse(any((row.worker_terminated,row.pipe_closed,row.job_closed,row.worker_handles_closed)))

    def test_untrusted_or_tampered_os_evidence_rejected(self):
        self.prepare();self.terminate_state()
        forged=OSAdapterEvidence.sign(adapter_id=ADAPTER,request_id=REQ,recovery_generation=0,kind='pipe_closed',observed_value='CLOSED',key=b'X'*48)
        with self.assertRaises(InvalidOSErrorEvidence):self.ledger.confirm_resource_closed(REQ,'pipe_closed',evidence=forged)
        valid=self.evidence(REQ,'pipe_closed')
        tampered=OSAdapterEvidence(valid.adapter_id,valid.request_id,valid.recovery_generation,valid.kind,'OPEN',valid.observed_at,valid.nonce,valid.signature_hex)
        with self.assertRaises(InvalidOSErrorEvidence):self.ledger.confirm_resource_closed(REQ,'pipe_closed',evidence=tampered)

    def test_os_evidence_nonce_cannot_be_replayed(self):
        self.prepare();self.terminate_state()
        proof=self.evidence(REQ,'pipe_closed')
        self.ledger.confirm_resource_closed(REQ,'pipe_closed',evidence=proof)
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.confirm_resource_closed(REQ,'pipe_closed',evidence=proof)

    def test_capacity_configuration_is_pinned_across_reopen(self):
        self.prepare()
        with self.assertRaises(GuardianLedgerError):
            GuardianLedger(self.path,max_active_requests=4,trusted_os_adapter_keys={ADAPTER:KEY})

    def test_full_lifecycle_requires_all_signed_os_evidence(self):
        self.prepare();self.terminate_state();self.confirm_all()
        self.assertEqual(self.ledger.close_if_resources_confirmed(REQ).state,S.CLOSED)
        self.assertEqual(self.ledger.active_count(),0)

    def test_restart_increments_generation_and_invalidates_old_resource_flags(self):
        self.prepare();self.terminate_state();self.confirm_all()
        old=self.ledger.get(REQ);self.assertTrue(old.pipe_closed)
        self.assertEqual(self.ledger.recover_after_restart(),1)
        new=self.ledger.get(REQ)
        self.assertEqual(new.state,S.UNKNOWN_QUARANTINED);self.assertEqual(new.recovery_generation,old.recovery_generation+1)
        self.assertFalse(any((new.worker_terminated,new.pipe_closed,new.job_closed,new.worker_handles_closed)))
        with self.assertRaises(InvalidOSErrorEvidence):self.ledger.confirm_resource_closed(REQ,'pipe_closed',evidence=self.evidence(REQ,'pipe_closed',generation=old.recovery_generation))
        with self.assertRaises(GuardianLedgerError):self.ledger.close_if_resources_confirmed(REQ)

    def test_close_event_failure_rolls_back_gate_release_and_capacity(self):
        self.prepare();self.ledger.recover_after_restart();self.confirm_all()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER fail_closed_event BEFORE INSERT ON guardian_events WHEN NEW.to_state='CLOSED' BEGIN SELECT RAISE(ABORT,'injected final close failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.ledger.close_if_resources_confirmed(REQ,evidence_by_resource=self.evidence_bundle())
        self.assertEqual(self.ledger.active_count(),1)
        with closing(self.ledger._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'1')
            self.assertEqual(db.execute("SELECT state FROM guardian_requests WHERE request_id=?",(REQ,)).fetchone()[0],'UNKNOWN_QUARANTINED')
        with closing(sqlite3.connect(self.path)) as db:db.execute('DROP TRIGGER fail_closed_event')
        self.ledger.close_if_resources_confirmed(REQ,evidence_by_resource=self.evidence_bundle())
        self.assertEqual(self.ledger.active_count(),0)

    def test_restart_transaction_failure_leaves_precommitted_gate_one(self):
        self.prepare();before=self.ledger.current_recovery_generation()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER fail_restart_update BEFORE UPDATE OF state ON guardian_requests BEGIN SELECT RAISE(ABORT,'injected restart failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.ledger.recover_after_restart()
        self.assertEqual(self.ledger.current_recovery_generation(),before)
        self.assertEqual(self.ledger.active_count(),1)
        with closing(self.ledger._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'1')
        with closing(sqlite3.connect(self.path)) as db:db.execute('DROP TRIGGER fail_restart_update')

    def test_restart_gate_stays_one_without_new_generation_evidence_after_reopen(self):
        self.prepare();self.terminate_state();self.confirm_all()
        self.ledger.recover_after_restart()
        with closing(self.ledger._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'1')
        reopened=GuardianLedger(self.path,max_active_requests=3,trusted_os_adapter_keys={ADAPTER:KEY})
        with closing(reopened._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'1')
        self.assertEqual(reopened.active_count(),1)
        with self.assertRaises(GuardianLedgerError):reopened.close_if_resources_confirmed(REQ)
        partial=self.evidence_bundle();partial.pop('job_closed')
        with self.assertRaises(GuardianLedgerError):reopened.close_if_resources_confirmed(REQ,evidence_by_resource=partial)
        self.assertEqual(reopened.active_count(),1)
        with closing(reopened._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'1')

    def test_restart_gate_releases_only_after_all_requests_close_atomically(self):
        self.prepare();self.prepare('b'*32);self.ledger.recover_after_restart()
        with closing(self.ledger._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'1')
        reopened=GuardianLedger(self.path,max_active_requests=3,trusted_os_adapter_keys={ADAPTER:KEY})
        with self.assertRaises(GuardianLedgerError):
            reopened.prepare(request_id='c'*32,handler_id='echo',gateway_pid=4000,gateway_sid='S-1-5-80-111-222-333-444-555',arguments_sha256=ARGS,policy_fingerprint=POLICY)
        self.confirm_all(REQ);reopened.close_if_resources_confirmed(REQ,evidence_by_resource=self.evidence_bundle(REQ))
        with closing(reopened._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'1')
        self.confirm_all('b'*32);reopened.close_if_resources_confirmed('b'*32,evidence_by_resource=self.evidence_bundle('b'*32))
        with closing(reopened._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'0')
        self.assertEqual(reopened.active_count(),0)

    def test_quarantine_worker_identity_requires_signed_current_generation_reconciliation(self):
        self.prepare();self.ledger.recover_after_restart()
        with self.assertRaises(InvalidOSErrorEvidence):self.ledger.record_worker_identity(REQ,worker_pid=5000,created_at='2026-12-19T00:00:00Z')
        bad=self.evidence(REQ,'worker_identity','5000:2026-12-19T00:00:00Z')
        bad=OSAdapterEvidence(bad.adapter_id,bad.request_id,bad.recovery_generation,bad.kind,bad.observed_value,bad.observed_at,bad.nonce,'0'*64)
        with self.assertRaises(InvalidOSErrorEvidence):self.ledger.record_worker_identity(REQ,worker_pid=5000,created_at='2026-12-19T00:00:00Z',evidence=bad)
        good=self.evidence(REQ,'worker_identity','5000:2026-12-19T00:00:00Z')
        row=self.ledger.record_worker_identity(REQ,worker_pid=5000,created_at='2026-12-19T00:00:00Z',evidence=good)
        self.assertEqual(row.worker_identity_generation,row.recovery_generation)

    def test_restart_capacity_remains_reserved_until_new_generation_evidence(self):
        self.prepare();self.prepare('b'*32);self.prepare('c'*32);self.ledger.recover_after_restart()
        with self.assertRaises(GuardianLedgerError):self.prepare('d'*32)
        for request_id in (REQ,'b'*32,'c'*32):
            self.confirm_all(request_id);self.ledger.close_if_resources_confirmed(request_id,evidence_by_resource=self.evidence_bundle(request_id))
        self.assertEqual(self.ledger.active_count(),0)
        self.prepare('d'*32);self.prepare('e'*32);self.prepare('f'*32)
        with self.assertRaises(CapacityExceeded):self.prepare('9'*32)

    def test_capacity_limit_is_atomic_with_prepare_and_idempotent_replay(self):
        self.prepare();self.prepare('b'*32);self.prepare('c'*32)
        self.assertEqual(self.ledger.active_count(),3)
        with self.assertRaises(CapacityExceeded):self.prepare('d'*32)
        self.prepare(REQ)
        self.assertEqual(self.ledger.active_count(),3)

    def test_mult_process_capacity_race_never_exceeds_limit(self):
        ctx=multiprocessing.get_context('spawn' if os.name=='nt' else 'fork');queue=ctx.Queue();barrier=ctx.Barrier(10);ids=[f'{i:032x}' for i in range(10)]
        processes=[ctx.Process(target=_multi_prepare,args=(str(self.path),rid,queue,barrier)) for rid in ids]
        for p in processes:p.start()
        # Drain before join: a child cannot exit until its queue feeder
        # flushes, so join-first can stall under load.
        outcomes=[queue.get(timeout=60) for _ in processes]
        for p in processes:p.join(30)
        self.assertTrue(all(p.exitcode==0 for p in processes),[p.exitcode for p in processes])
        self.assertEqual(sum(1 for x in outcomes if x[0]=='ok'),3)
        self.assertEqual(sum(1 for x in outcomes if x[0]=='error' and x[1]=='CapacityExceeded'),7)
        self.assertEqual(GuardianLedger(self.path,max_active_requests=3).active_count(),3)

    def test_mult_process_same_request_id_has_one_reservation(self):
        ctx=multiprocessing.get_context('spawn' if os.name=='nt' else 'fork');queue=ctx.Queue();barrier=ctx.Barrier(8)
        processes=[ctx.Process(target=_multi_prepare,args=(str(self.path),REQ,queue,barrier)) for _ in range(8)]
        for p in processes:p.start()
        outcomes=[queue.get(timeout=60) for _ in processes]
        for p in processes:p.join(30)
        self.assertTrue(all(p.exitcode==0 for p in processes),[p.exitcode for p in processes])
        self.assertTrue(all(x[0]=='ok' for x in outcomes),outcomes)
        self.assertEqual(sum(1 for x in outcomes if x[1] is True),1)
        self.assertEqual(GuardianLedger(self.path,max_active_requests=3).active_count(),1)

    def test_cas_update_rowcount_and_event_failure_roll_back(self):
        self.prepare()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER fail_event BEFORE INSERT ON guardian_events WHEN NEW.to_state='CONTAINED' BEGIN SELECT RAISE(ABORT,'injected event failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.ledger.transition(REQ,expected=S.PREPARED,target=S.CONTAINED)
        self.assertEqual(self.ledger.get(REQ).state,S.PREPARED)
        with closing(sqlite3.connect(self.path)) as db:db.execute('DROP TRIGGER fail_event')
        self.ledger.transition(REQ,expected=S.PREPARED,target=S.CONTAINED)
        with self.assertRaises(GuardianLedgerError):self.ledger.transition(REQ,expected=S.PREPARED,target=S.CONTAINED)

    def test_prepare_database_failure_rolls_back_capacity_reservation(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TRIGGER fail_prepared_event BEFORE INSERT ON guardian_events WHEN NEW.to_state='PREPARED' BEGIN SELECT RAISE(ABORT,'injected prepare failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):self.prepare()
        self.assertEqual(self.ledger.active_count(),0)
        with closing(sqlite3.connect(self.path)) as db:db.execute('DROP TRIGGER fail_prepared_event')
        self.prepare();self.assertEqual(self.ledger.active_count(),1)

    def test_database_open_failure_fails_closed(self):
        with mock.patch.object(self.ledger,'_connect',side_effect=sqlite3.OperationalError('injected disk failure')):
            with self.assertRaises(sqlite3.OperationalError):self.prepare()
            with self.assertRaises(sqlite3.OperationalError):self.ledger.active_count()

    def test_r1_migration_blocks_legacy_termination_flags_until_new_generation_reconciliation(self):
        old=Path(self.temp.name)/'r1_all_flags.sqlite3'
        db=sqlite3.connect(old)
        db.executescript("""CREATE TABLE guardian_requests(request_id TEXT PRIMARY KEY,handler_id TEXT NOT NULL,gateway_pid INTEGER NOT NULL,gateway_sid TEXT NOT NULL,arguments_sha256 TEXT NOT NULL,policy_fingerprint TEXT NOT NULL,protocol_version INTEGER NOT NULL,state TEXT NOT NULL,worker_pid INTEGER,worker_created_at TEXT,worker_terminated INTEGER NOT NULL DEFAULT 0,pipe_closed INTEGER NOT NULL DEFAULT 0,job_closed INTEGER NOT NULL DEFAULT 0,worker_handles_closed INTEGER NOT NULL DEFAULT 0,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,terminal_at TEXT,reason_code TEXT); CREATE TABLE guardian_events(event_id INTEGER PRIMARY KEY AUTOINCREMENT,request_id TEXT NOT NULL,from_state TEXT,to_state TEXT NOT NULL,occurred_at TEXT NOT NULL,reason_code TEXT,FOREIGN KEY(request_id) REFERENCES guardian_requests(request_id)); INSERT INTO guardian_requests(request_id,handler_id,gateway_pid,gateway_sid,arguments_sha256,policy_fingerprint,protocol_version,state,worker_terminated,pipe_closed,job_closed,worker_handles_closed,created_at,updated_at) VALUES('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa','echo',4000,'S-1-5-80-111-222-333-444-555','1111111111111111111111111111111111111111111111111111111111111111','2222222222222222222222222222222222222222222222222222222222222222',1,'TERMINATION_CONFIRMED',1,1,1,1,'now','now'); PRAGMA user_version=1;""")
        db.close()
        migrated=GuardianLedger(old,max_active_requests=3,trusted_os_adapter_keys={ADAPTER:KEY})
        row=migrated.get(REQ)
        self.assertEqual(row.state,S.TERMINATION_CONFIRMED)
        self.assertFalse(any((row.worker_terminated,row.pipe_closed,row.job_closed,row.worker_handles_closed)))
        self.assertEqual(migrated.active_count(),1)
        with self.assertRaises(GuardianLedgerError):migrated.close_if_resources_confirmed(REQ)
        self.assertEqual(migrated.active_count(),1)
        self.assertEqual(migrated.recover_after_restart(),1)
        self.assertEqual(migrated.current_recovery_generation(),1)
        for resource in ('worker_terminated','pipe_closed','job_closed','worker_handles_closed'):
            proof=OSAdapterEvidence.sign(adapter_id=ADAPTER,request_id=REQ,recovery_generation=1,
                kind=resource,observed_value='CLOSED',key=KEY)
            migrated.confirm_resource_closed(REQ,resource,evidence=proof)
        self.assertEqual(migrated.close_if_resources_confirmed(REQ,evidence_by_resource={resource:OSAdapterEvidence.sign(adapter_id=ADAPTER,request_id=REQ,recovery_generation=1,kind=resource,observed_value='CLOSED',key=KEY) for resource in ('worker_terminated','pipe_closed','job_closed','worker_handles_closed')}).state,S.CLOSED)
        self.assertEqual(migrated.active_count(),0)

    def test_r2_upgrade_installs_gate_for_existing_unreconciled_legacy_flags(self):
        self.prepare();self.terminate_state();self.confirm_all()
        with closing(self.ledger._connect()) as db:
            db.execute("DELETE FROM guardian_meta WHERE key='migration_reconciliation_required'")
            db.execute("UPDATE guardian_requests SET worker_terminated=1,pipe_closed=1,job_closed=1,worker_handles_closed=1 WHERE request_id=?",(REQ,))
            db.execute("PRAGMA user_version=2")
        upgraded=GuardianLedger(self.path,max_active_requests=3,trusted_os_adapter_keys={ADAPTER:KEY})
        self.assertEqual(upgraded.active_count(),1)
        with self.assertRaises(GuardianLedgerError):upgraded.close_if_resources_confirmed(REQ)
        self.assertEqual(upgraded.active_count(),1)
        upgraded.recover_after_restart()
        self.confirm_all()
        self.assertEqual(upgraded.close_if_resources_confirmed(REQ,evidence_by_resource=self.evidence_bundle()).state,S.CLOSED)
        self.assertEqual(upgraded.active_count(),0)

    def test_close_requires_four_persisted_current_generation_evidence_records(self):
        self.prepare();self.terminate_state();self.ledger.recover_after_restart();self.confirm_all()
        with closing(self.ledger._connect()) as db:
            db.execute("DELETE FROM guardian_os_evidence WHERE request_id=? AND kind='job_closed'",(REQ,))
        with self.assertRaises(GuardianLedgerError):self.ledger.close_if_resources_confirmed(REQ)
        self.assertEqual(self.ledger.active_count(),1)
        with closing(self.ledger._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'1')

    def test_close_accepts_worker_identity_evidence_alongside_four_resource_records(self):
        self.prepare()
        self.ledger.record_worker_identity(REQ,worker_pid=5000,created_at='2026-12-19T00:00:00Z')
        self.terminate_state();self.confirm_all()
        self.assertEqual(self.ledger.close_if_resources_confirmed(REQ).state,S.CLOSED)
        self.assertEqual(self.ledger.active_count(),0)

    def test_no_native_handles_or_raw_payload_are_persisted(self):
        self.prepare();self.ledger.record_worker_identity(REQ,worker_pid=5000,created_at='creation-identity')
        with closing(sqlite3.connect(self.path)) as db:
            cols={r[1] for r in db.execute('PRAGMA table_info(guardian_requests)')}
            self.assertNotIn('process_handle',cols);self.assertNotIn('job_handle',cols)
            self.assertNotIn('raw_arguments',cols);self.assertNotIn('approval_ticket',cols)

    def test_restart_with_no_active_requests_does_not_leave_gate_closed(self):
        self.assertEqual(self.ledger.active_count(),0)
        self.assertEqual(self.ledger.recover_after_restart(),0)
        with closing(self.ledger._connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],'0')
        row,created=self.prepare('b'*32)
        self.assertTrue(created)
        self.assertEqual(row.state,S.PREPARED)

if __name__=='__main__':unittest.main()
