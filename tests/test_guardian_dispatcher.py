import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from xg_platform.guardian_authorization import (
    AuthorizationBinding, AuthorizationTicketClaims, GuardianAuthorizationLedger,
    KeyStatus, SignedAuthorizationTicket, canonical_ticket_claims,
)
from xg_platform.guardian_dispatcher import (
    GuardianDispatcher, GuardianDispatcherState,
)
from xg_platform.guardian_authenticated_session import (
    GuardianSessionAuthority, PeerIdentity,
)
from xg_platform.guardian_owner_thread import GuardianOwnerThread, OwnerThreadState


SID="S-1-5-80-1-2-3-4-5"


class FakeKeys:
    def key_status(self,key_id): return KeyStatus.ACTIVE
    def verify(self,key_id,canonical,signature): return signature == b"sig:"+canonical[:12]
    def sign(self,key_id,canonical): return b"sig:"+canonical[:12]


class FakeGuard:
    was_abandoned=False
    def __init__(self): self.owner=None
    def bind(self): self.owner=threading.get_ident()
    def assert_owned_by_current_thread(self):
        if self.owner != threading.get_ident(): raise RuntimeError("wrong owner thread")
    def release(self): self.assert_owned_by_current_thread()


class GuardianDispatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"auth.sqlite3"
        self.clock=lambda:1010
        self.ledger=GuardianAuthorizationLedger(self.path,clock=self.clock)
        self.keys=FakeKeys()
        self.payload=b'{"action":"read","target":"project"}'
        self.claims=AuthorizationTicketClaims(
            ticket_id="1"*32,request_id="2"*32,issuer_id="approval-authority",
            audience="XGPlatformGuardian",gateway_sid=SID,gateway_pid=4242,
            gateway_creation_filetime=123456789,guardian_sid="S-1-5-80-9-8-7-6-5",
            guardian_pid=5252,guardian_creation_filetime=987654321,
            guardian_instance_id="d"*32,owner_generation=7,session_id="3"*32,
            connection_binding_id="4"*32,operation="CREATE_REQUEST",handler_id="read_project",
            capability="project.read",payload_sha256=hashlib.sha256(self.payload).hexdigest(),
            policy_fingerprint="b"*64,resource_type="project",resource_id="project:alpha",
            issued_at=1000,expires_at=1120,nonce="c"*64)
        self.ticket=SignedAuthorizationTicket(self.claims,"approval-key-v1",
            self.keys.sign("approval-key-v1",canonical_ticket_claims(self.claims)))
        self.binding=AuthorizationBinding(**{name:getattr(self.claims,name)
            for name in AuthorizationBinding.__dataclass_fields__})
        self.session_authority=GuardianSessionAuthority(
            guardian_identity=PeerIdentity(self.claims.guardian_sid,self.claims.guardian_pid,
                                           self.claims.guardian_creation_filetime),
            guardian_instance_id=self.claims.guardian_instance_id,
            owner_generation=self.claims.owner_generation)
        self.peer=self.session_authority.open_offline_connection(
            peer_identity=PeerIdentity(self.claims.gateway_sid,self.claims.gateway_pid,
                                       self.claims.gateway_creation_filetime),
            connection_binding_id=self.claims.connection_binding_id)
        self.session=self.session_authority.establish_offline_session(
            self.peer,session_id=self.claims.session_id)
        self.guard=FakeGuard()
        def acquire():
            self.guard.bind()
            return self.guard
        self.called=[]
        self.owner=GuardianOwnerThread(
            acquire_guard=acquire,
            handlers={"read_project":lambda payload:self.called.append(payload) or b"read-only-result"},
            claim_dispatch_intent=self.ledger.claim_dispatch_intent,
            start_dispatch_intent=self.ledger.start_dispatch_intent,
            complete_dispatch_intent=self.ledger.complete_dispatch_intent,
            dispatch_only=True)
        self.dispatcher=GuardianDispatcher(self.ledger,self.owner,self.keys,self.session_authority)
        self.ledger.register_issued_ticket(self.ticket)
        self.owner.start()

    def tearDown(self):
        if self.owner.state is OwnerThreadState.READY:
            self.owner.stop()
        self.ledger.close()
        self.tmp.cleanup()

    def test_only_new_prepared_request_enters_owner_thread_and_completes(self):
        submission=self.dispatcher.dispatch(self.ticket,self.session,self.payload)
        self.assertEqual(submission.result.value,"NEW_PREPARED")
        self.assertEqual(submission.future.result(2),b"read-only-result")
        intent=self.ledger.get_dispatch_intent(self.claims.request_id)
        self.assertEqual(intent[11],"COMPLETED")
        self.assertEqual(self.called,[self.payload])
        self.assertEqual(self.dispatcher.state,GuardianDispatcherState.READY)

    def test_duplicate_request_is_query_only_and_never_reenters_queue(self):
        first=self.dispatcher.dispatch(self.ticket,self.session,self.payload)
        self.assertEqual(first.future.result(2),b"read-only-result")
        second=self.dispatcher.dispatch(self.ticket,self.session,self.payload)
        self.assertEqual(second.result.value,"ALREADY_CONSUMED_QUERY_ONLY")
        self.assertIsNone(second.future)
        self.assertEqual(self.called,[self.payload])

    def test_commit_uncertain_fences_dispatcher_without_owner_submission(self):
        def commit_then_lose_ack(db):
            db.execute("COMMIT")
            raise OSError("ack lost")
        with patch.object(GuardianAuthorizationLedger,"_commit",side_effect=commit_then_lose_ack):
            result=self.dispatcher.dispatch(self.ticket,self.session,self.payload)
        self.assertEqual(result.result.value,"COMMIT_UNCERTAIN")
        self.assertIsNone(result.future)
        self.assertEqual(self.dispatcher.state,GuardianDispatcherState.RECOVERY_ONLY)
        self.assertEqual(self.called,[])
        with self.assertRaises(Exception):
            self.dispatcher.dispatch(self.ticket,self.session,self.payload)

    def test_payload_digest_mismatch_is_rejected_before_ticket_consumption(self):
        with self.assertRaises(Exception):
            self.dispatcher.dispatch(self.ticket,self.session,b"tampered")
        self.assertIsNone(self.ledger.get_dispatch_intent(self.claims.request_id))
        self.assertEqual(self.called,[])

    def test_caller_supplied_authorization_binding_is_rejected_before_ticket_consumption(self):
        with self.assertRaises(Exception):
            self.dispatcher.dispatch(self.ticket,self.binding,self.payload)
        self.assertIsNone(self.ledger.get_dispatch_intent(self.claims.request_id))
        self.assertEqual(self.called,[])

    def test_connection_close_waits_through_dispatch_queue_admission(self):
        entered=threading.Event()
        release=threading.Event()
        closed=threading.Event()
        original_submit=self.dispatcher._submit.submit
        submissions=[]
        close_errors=[]

        def blocked_submit(*args,**kwargs):
            entered.set()
            if not release.wait(2):
                raise TimeoutError("test dispatch admission release timed out")
            return original_submit(*args,**kwargs)

        def dispatch():
            submissions.append(self.dispatcher.dispatch(self.ticket,self.session,self.payload))

        def close():
            try:
                self.session_authority.close_connection(self.peer)
            except Exception as exc:
                close_errors.append(exc)
            finally:
                closed.set()

        with patch.object(type(self.dispatcher._submit),"submit",side_effect=blocked_submit):
            dispatch_thread=threading.Thread(target=dispatch)
            dispatch_thread.start()
            self.assertTrue(entered.wait(1))
            close_thread=threading.Thread(target=close)
            close_thread.start()
            self.assertFalse(closed.wait(0.05))
            release.set()
            dispatch_thread.join(2)
            close_thread.join(2)
        self.assertFalse(dispatch_thread.is_alive())
        self.assertFalse(close_thread.is_alive())
        self.assertEqual(close_errors,[])
        self.assertTrue(closed.is_set())
        self.assertEqual(submissions[0].result.value,"NEW_PREPARED")
        self.assertEqual(submissions[0].future.result(2),b"read-only-result")
        with self.assertRaises(Exception):
            self.dispatcher.dispatch(self.ticket,self.session,self.payload)


if __name__ == "__main__":
    unittest.main()
