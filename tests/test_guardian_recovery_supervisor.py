import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from xg_platform.guardian_authorization import (
    AuthorizationBinding, AuthorizationError, AuthorizationTicketClaims,
    GuardianAuthorizationLedger, KeyStatus, SignedAuthorizationTicket,
    canonical_ticket_claims,
)
from xg_platform.guardian_recovery_supervisor import (
    GuardianRecoverySupervisor, RecoveryFenceProof, RecoverySupervisorState,
)

SID="S-1-5-80-1-2-3-4-5"


class FakeKeys:
    def key_status(self,key_id): return KeyStatus.ACTIVE
    def verify(self,key_id,canonical,signature): return signature == b"sig:"+canonical[:12]
    def sign(self,key_id,canonical): return b"sig:"+canonical[:12]


class GuardianRecoverySupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"auth.sqlite3"
        self.clock=lambda:1010
        self.ledger=GuardianAuthorizationLedger(self.path,clock=self.clock)
        self.keys=FakeKeys()
        self.supervisor=GuardianRecoverySupervisor(self.ledger)
        self.request_ids=[]

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def create_intent(self, index, target_state):
        payload=(f"payload-{index}").encode()
        claims=AuthorizationTicketClaims(
            ticket_id=f"{index+1:032x}",request_id=f"{index+10:032x}",
            issuer_id="approval-authority",audience="XGPlatformGuardian",
            gateway_sid=SID,gateway_pid=4242,gateway_creation_filetime=123456789,
            guardian_sid="S-1-5-80-9-8-7-6-5",guardian_pid=5252,
            guardian_creation_filetime=987654321,guardian_instance_id="d"*32,
            owner_generation=7,session_id="3"*32,connection_binding_id="4"*32,
            operation="CREATE_REQUEST",handler_id="read_project",capability="project.read",
            payload_sha256=hashlib.sha256(payload).hexdigest(),policy_fingerprint="b"*64,
            resource_type="project",resource_id=f"project:{index}",
            issued_at=1000,expires_at=1120,nonce=f"{index+100:064x}")
        ticket=SignedAuthorizationTicket(claims,"approval-key-v1",
            self.keys.sign("approval-key-v1",canonical_ticket_claims(claims)))
        binding=AuthorizationBinding(**{name:getattr(claims,name) for name in AuthorizationBinding.__dataclass_fields__})
        self.ledger.register_issued_ticket(ticket)
        self.assertEqual(self.ledger.prepare_dispatch(ticket,binding,self.keys).value,"NEW_PREPARED")
        digest=hashlib.sha256(__import__("json").dumps(
            {name:getattr(binding,name) for name in binding.__dataclass_fields__},
            sort_keys=True,separators=(",",":")).encode()).hexdigest()
        if target_state in ("CLAIMED","RUNNING"):
            self.assertTrue(self.ledger.claim_dispatch_intent(claims.request_id,7,digest))
        if target_state=="RUNNING":
            self.assertTrue(self.ledger.start_dispatch_intent(claims.request_id,7,digest))
        self.request_ids.append(claims.request_id)
        return claims.request_id

    def test_restart_classifies_prepared_claimed_and_running_without_replay(self):
        self.create_intent(0,"PREPARED")
        self.create_intent(1,"CLAIMED")
        self.create_intent(2,"RUNNING")
        self.assertEqual(len(self.supervisor.inspect()),3)
        self.ledger.close()
        self.ledger=GuardianAuthorizationLedger(self.path,clock=self.clock)
        self.supervisor=GuardianRecoverySupervisor(self.ledger)
        proof=RecoveryFenceProof("e"*32,8,"f"*64)
        report=self.supervisor.reconcile_after_restart(proof)
        self.assertEqual(report.outcomes,(
            (self.request_ids[0],"PREPARED","FAILED_NO_EFFECT"),
            (self.request_ids[1],"CLAIMED","FAILED_NO_EFFECT"),
            (self.request_ids[2],"RUNNING","UNKNOWN_QUARANTINED")))
        self.assertEqual(self.supervisor.state,RecoverySupervisorState.RECOVERY_ONLY)
        # P0-G: the unresolved UNKNOWN remains an inspect() blocker until
        # an audited resolution is recorded.
        self.assertEqual(self.supervisor.inspect(),
                         ((self.request_ids[2],"d"*32,7,"UNKNOWN_QUARANTINED"),))
        for request_id,event_type in zip(self.request_ids,(
            "RECOVERY_FAILED_NO_EFFECT","RECOVERY_FAILED_NO_EFFECT","RECOVERY_UNKNOWN_QUARANTINED")):
            events=self.ledger.dispatch_events(request_id)
            self.assertEqual(events[-1][1],event_type)
        self.assertEqual([len(self.ledger.dispatch_events(r)) for r in self.request_ids],[2,3,4])
        with self.assertRaises(AuthorizationError):
            self.supervisor.reconcile_after_restart(proof)

    def test_recovery_rejects_non_monotonic_generation_without_mutation(self):
        request_id=self.create_intent(0,"RUNNING")
        with self.assertRaises(AuthorizationError):
            self.supervisor.reconcile_after_restart(RecoveryFenceProof("e"*32,7,"f"*64))
        self.assertEqual(self.ledger.get_dispatch_intent(request_id)[11],"RUNNING")
        self.assertEqual(self.supervisor.state,RecoverySupervisorState.RECOVERY_ONLY)

    def test_recovery_commit_ack_loss_fences_supervisor(self):
        request_id=self.create_intent(0,"RUNNING")
        original=self.ledger._commit
        def commit_then_lose_ack(db):
            db.execute("COMMIT")
            raise OSError("commit acknowledgement lost")
        from unittest.mock import patch
        with patch.object(GuardianAuthorizationLedger,"_commit",side_effect=commit_then_lose_ack):
            with self.assertRaises(AuthorizationError):
                self.supervisor.reconcile_after_restart(RecoveryFenceProof("e"*32,8,"f"*64))
        self.assertEqual(self.supervisor.state,RecoverySupervisorState.RECOVERY_ONLY)
        self.assertEqual(self.ledger.get_dispatch_intent(request_id)[11],"UNKNOWN_QUARANTINED")

    def test_existing_v2_ledger_migrates_atomically_to_v3(self):
        self.ledger.close()
        db=sqlite3.connect(self.path)
        try:
            db.execute("DROP TRIGGER guardian_dispatch_intents_transition")
            from xg_platform.guardian_authorization import GuardianAuthorizationLedger as Ledger
            db.execute(Ledger._INTENT_TRANSITION_TRIGGER_V2)
            db.execute("UPDATE guardian_authorization_meta SET value='2' WHERE key='schema_version'")
            db.commit()
        finally:
            db.close()
        self.ledger=GuardianAuthorizationLedger(self.path,clock=self.clock)
        db=sqlite3.connect(self.path)
        try:
            self.assertEqual(db.execute("SELECT value FROM guardian_authorization_meta WHERE key='schema_version'").fetchone()[0],"3")
            trigger=db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='guardian_dispatch_intents_transition'").fetchone()[0]
            self.assertIn("FAILED_NO_EFFECT",trigger)
        finally:
            db.close()
        self.assertEqual(self.ledger.dispatch_recovery_candidates(),())

    def test_recovery_proof_requires_distinct_process_instance(self):
        request_id=self.create_intent(0,"PREPARED")
        with self.assertRaises(AuthorizationError):
            self.supervisor.reconcile_after_restart(RecoveryFenceProof("d"*32,8,"f"*64))
        self.assertEqual(self.ledger.get_dispatch_intent(request_id)[11],"PREPARED")


if __name__ == "__main__":
    unittest.main()
