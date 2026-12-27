import os
import tempfile
import threading
import multiprocessing
import sqlite3
import unittest
from unittest.mock import patch
from contextlib import closing
from pathlib import Path

from xg_platform.guardian_handshake_contract import GuardianGatewayHandshake, HandshakeIdentity, HandshakeRole, ProofStage
from xg_platform.guardian_authorization import (
    AuthorizationError, AuthorizationTicketClaims, SignedAuthorizationTicket,
    AuthorizationBinding, AuthorizationKeyProvider, KeyStatus, TicketConsumeResult,
    TicketReplayError, GuardianAuthorizationLedger, GuardianTicketIssuer, GuardianTicketVerifier,
    DispatchPrepareResult, canonical_ticket_claims, _WindowsDatabasePathPin,
)

SID="S-1-5-80-1-2-3-4-5"
HEX="a"*64
class FakeKeys:
    def __init__(self):
        self.statuses={"approval-key-v1":KeyStatus.ACTIVE}; self.active="approval-key-v1"; self.calls=[]
    def active_signing_key_id(self): return self.active
    def key_status(self,key_id): self.calls.append(("status",key_id)); return self.statuses.get(key_id,KeyStatus.UNKNOWN)
    def rotate_signing_key(self):
        self.statuses[self.active]=KeyStatus.VERIFY_ONLY
        self.active="approval-key-v2"; self.statuses[self.active]=KeyStatus.ACTIVE
        return self.active
    def revoke_signing_key(self,key_id): self.statuses[key_id]=KeyStatus.REVOKED
    def sign(self,key_id,canonical_claims): return b"fake-signature:"+canonical_claims[:16]
    def verify(self,key_id,canonical_claims,signature):
        self.calls.append(("verify",key_id))
        return signature==self.sign(key_id,canonical_claims)

def make_claims(**changes):
    values=dict(ticket_id="1"*32,request_id="2"*32,issuer_id="approval-authority",
        audience="XGPlatformGuardian",gateway_sid=SID,gateway_pid=4242,
        gateway_creation_filetime=123456789,guardian_sid="S-1-5-80-9-8-7-6-5",
        guardian_pid=5252,guardian_creation_filetime=987654321,
        guardian_instance_id="d"*32,owner_generation=7,session_id="3"*32,
        connection_binding_id="4"*32,operation="CREATE_REQUEST",handler_id="read_project",
        capability="project.read",payload_sha256=HEX,policy_fingerprint="b"*64,
        resource_type="project",resource_id="project:alpha",issued_at=1000,
        expires_at=1120,nonce="c"*64)
    values.update(changes)
    return AuthorizationTicketClaims(**values)

def make_ticket(claims=None, keys=None):
    claims=claims or make_claims(); keys=keys or FakeKeys()
    return SignedAuthorizationTicket(claims,"approval-key-v1",keys.sign("approval-key-v1",canonical_ticket_claims(claims)))

def make_binding(c=None):
    c=c or make_claims()
    return AuthorizationBinding(**{name:getattr(c,name) for name in AuthorizationBinding.__dataclass_fields__})

def _multi_consume(path, args, queue):
    try:
        queue.put(GuardianAuthorizationLedger(path).consume_once(*args))
    except BaseException as exc:
        queue.put(("ERROR", type(exc).__name__))

class FakeClock:
    def __init__(self, value=1010): self.value=value
    def __call__(self): return self.value

class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"guardian-auth.sqlite3"
        self.clock=FakeClock()
        self.ledger=GuardianAuthorizationLedger(self.path,clock=self.clock)
        self.keys=FakeKeys(); self.verifier=GuardianTicketVerifier(self.ledger,self.keys)
        self.ticket=make_ticket(keys=self.keys); self.binding=make_binding()
    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def test_approval_issuer_signs_and_registers_only_with_active_key(self):
        issuer=GuardianTicketIssuer(self.ledger,self.keys)
        issued=issuer.issue(self.ticket.claims)
        self.assertEqual(issued,self.ticket)
        self.assertEqual(self.verifier.verify_and_consume(issued,self.binding),TicketConsumeResult.CONSUMED)

    def test_approval_issuer_rotates_key_without_exporting_private_material(self):
        issuer=GuardianTicketIssuer(self.ledger,self.keys)
        self.assertEqual(issuer.rotate_signing_key(),"approval-key-v2")
        self.assertEqual(self.keys.key_status("approval-key-v1"),KeyStatus.VERIFY_ONLY)
        self.assertEqual(self.keys.key_status("approval-key-v2"),KeyStatus.ACTIVE)

    def test_approval_issuer_revokes_key_in_provider_and_durable_ledger(self):
        issuer=GuardianTicketIssuer(self.ledger,self.keys)
        issuer.revoke_signing_key("approval-key-v1","KEY_COMPROMISED")
        self.assertEqual(self.keys.key_status("approval-key-v1"),KeyStatus.REVOKED)
        with self.assertRaises(AuthorizationError):
            self.verifier.verify_and_consume(self.ticket,self.binding)

    def test_ticket_is_consumed_once_and_duplicate_returns_query_only_status(self):
        self.ledger.register_issued_ticket(self.ticket)
        self.assertEqual(self.verifier.verify_and_consume(self.ticket,self.binding),TicketConsumeResult.CONSUMED)
        reopened=GuardianAuthorizationLedger(self.path,clock=self.clock)
        self.assertEqual(GuardianTicketVerifier(reopened,self.keys).verify_and_consume(self.ticket,self.binding),TicketConsumeResult.ALREADY_CONSUMED)

    def test_ticket_consumption_and_prepared_intent_are_atomic_and_query_only_on_duplicate(self):
        self.ledger.register_issued_ticket(self.ticket)
        self.assertIs(self.ledger.prepare_dispatch(self.ticket,self.binding,self.keys),DispatchPrepareResult.NEW_PREPARED)
        intent=self.ledger.get_dispatch_intent(self.ticket.claims.request_id)
        self.assertEqual(intent[1],self.ticket.claims.ticket_id)
        self.assertEqual(intent[3],self.ticket.claims.owner_generation)
        self.assertEqual(intent[11],"PREPARED")
        self.assertIs(self.ledger.prepare_dispatch(self.ticket,self.binding,self.keys),DispatchPrepareResult.ALREADY_CONSUMED_QUERY_ONLY)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guardian_ticket_consumptions").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guardian_dispatch_intents").fetchone()[0],1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guardian_dispatch_events").fetchone()[0],1)

    def test_dispatch_intent_claim_is_generation_and_digest_bound_cas(self):
        self.ledger.register_issued_ticket(self.ticket)
        self.ledger.prepare_dispatch(self.ticket,self.binding,self.keys)
        intent=self.ledger.get_dispatch_intent(self.ticket.claims.request_id)
        digest=intent[4]
        self.assertFalse(self.ledger.claim_dispatch_intent(self.ticket.claims.request_id,8,digest))
        self.assertFalse(self.ledger.claim_dispatch_intent(self.ticket.claims.request_id,7,"0"*64))
        self.assertTrue(self.ledger.claim_dispatch_intent(self.ticket.claims.request_id,7,digest))
        self.assertFalse(self.ledger.claim_dispatch_intent(self.ticket.claims.request_id,7,digest))
        self.assertEqual(self.ledger.get_dispatch_intent(self.ticket.claims.request_id)[11],"CLAIMED")

    def test_concurrent_same_ticket_prepares_exactly_one_intent(self):
        self.ledger.register_issued_ticket(self.ticket)
        outcomes=[]
        lock=threading.Lock()
        def run():
            local=GuardianAuthorizationLedger(self.path,clock=self.clock)
            try:
                result=local.prepare_dispatch(self.ticket,self.binding,self.keys)
                with lock: outcomes.append(result)
            finally:
                local.close()
        threads=[threading.Thread(target=run) for _ in range(12)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(10)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(outcomes.count(DispatchPrepareResult.NEW_PREPARED),1)
        self.assertEqual(outcomes.count(DispatchPrepareResult.ALREADY_CONSUMED_QUERY_ONLY),11)
        self.assertEqual(self.ledger.get_dispatch_intent(self.ticket.claims.request_id)[11],"PREPARED")

    def test_commit_acknowledgement_loss_returns_uncertain_and_never_dispatch_permit(self):
        self.ledger.register_issued_ticket(self.ticket)
        def commit_then_lose_ack(db):
            db.execute("COMMIT")
            raise OSError("simulated lost COMMIT acknowledgement")
        with patch.object(GuardianAuthorizationLedger,"_commit",side_effect=commit_then_lose_ack):
            result=self.ledger.prepare_dispatch(self.ticket,self.binding,self.keys)
        self.assertIs(result,DispatchPrepareResult.COMMIT_UNCERTAIN)
        # The transaction may in fact have committed; the result is still not
        # NEW_PREPARED, so caller is forbidden from submitting to Owner Thread.
        self.assertEqual(self.ledger.get_dispatch_intent(self.ticket.claims.request_id)[11],"PREPARED")

    def test_commit_failure_before_commit_returns_uncertain_and_rolls_back(self):
        self.ledger.register_issued_ticket(self.ticket)
        with patch.object(GuardianAuthorizationLedger,"_commit",side_effect=OSError("commit failed")):
            result=self.ledger.prepare_dispatch(self.ticket,self.binding,self.keys)
        self.assertIs(result,DispatchPrepareResult.COMMIT_UNCERTAIN)
        self.assertIsNone(self.ledger.get_dispatch_intent(self.ticket.claims.request_id))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guardian_ticket_consumptions").fetchone()[0],0)

    def test_dispatch_intent_binding_columns_are_immutable(self):
        self.ledger.register_issued_ticket(self.ticket)
        self.ledger.prepare_dispatch(self.ticket,self.binding,self.keys)
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE guardian_dispatch_intents SET owner_generation=99 WHERE request_id=?",
                           (self.ticket.claims.request_id,))

    def test_v1_schema_migrates_without_losing_ticket_history(self):
        path=Path(self.tmp.name)/"legacy-v1.sqlite3"
        legacy=GuardianAuthorizationLedger(path,clock=self.clock)
        legacy.register_issued_ticket(self.ticket)
        legacy.close()
        with closing(sqlite3.connect(path)) as db:
            for name, in db.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'guardian_dispatch_%'").fetchall():
                db.execute(f'DROP TRIGGER "{name}"')
            db.execute("DROP TABLE guardian_dispatch_events")
            db.execute("DROP TABLE guardian_dispatch_intents")
            db.execute("UPDATE guardian_authorization_meta SET value='1' WHERE key='schema_version'")
            db.commit()
        migrated=GuardianAuthorizationLedger(path,clock=self.clock)
        try:
            with closing(migrated._connect()) as db:
                self.assertEqual(db.execute("SELECT value FROM guardian_authorization_meta WHERE key='schema_version'").fetchone()[0],"3")
                self.assertEqual(db.execute("SELECT COUNT(*) FROM guardian_issued_tickets").fetchone()[0],1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM guardian_ticket_consumptions").fetchone()[0],0)
        finally:
            migrated.close()

    def test_p0d_handshake_consumes_nonce_through_durable_sqlite_registry(self):
        class Proofs:
            def create_proof(self, transcript, role, stage):
                return (role.value+":"+stage.value).encode("ascii")
            def verify_proof(self, transcript, role, stage, proof):
                return proof==(role.value+":"+stage.value).encode("ascii")
        gateway_id=HandshakeIdentity(HandshakeRole.GATEWAY,SID,4242,123456789,"a"*32)
        guardian_id=HandshakeIdentity(HandshakeRole.GUARDIAN,"S-1-5-80-9-8-7-6-5",5252,987654321,"b"*32)
        gateway=GuardianGatewayHandshake(gateway_id,guardian_id,"c"*32,((1,0),),(1,0),Proofs())
        guardian=GuardianGatewayHandshake(guardian_id,gateway_id,"c"*32,((1,0),),(1,0),Proofs(),self.ledger)
        client_hello=gateway.begin_gateway()
        server_hello=guardian.accept_gateway_hello(client_hello)
        gateway.accept_guardian_hello(server_hello)
        client_proof=gateway.make_client_proof()
        guardian.verify_client_proof(client_proof)
        self.assertEqual(guardian.state.value,"CLIENT_AUTHENTICATED")
        reopened=GuardianAuthorizationLedger(self.path,clock=self.clock)
        self.assertFalse(reopened.consume_once(client_hello.session_id,client_hello.challenge,
                                               server_hello.challenge,"c"*32))

    def test_handshake_replay_is_atomic_and_survives_reopen(self):
        args=("1"*32,"a"*64,"b"*64,"2"*32)
        self.assertTrue(self.ledger.consume_once(*args))
        self.assertFalse(GuardianAuthorizationLedger(self.path).consume_once(*args))

    def test_concurrent_handshake_replay_has_exactly_one_winner(self):
        args=("1"*32,"a"*64,"b"*64,"2"*32); results=[]; lock=threading.Lock()
        def run():
            result=GuardianAuthorizationLedger(self.path).consume_once(*args)
            with lock: results.append(result)
        threads=[threading.Thread(target=run) for _ in range(16)]
        for t in threads:t.start()
        for t in threads:t.join(5)
        self.assertEqual(results.count(True),1); self.assertEqual(results.count(False),15)

    def test_concurrent_process_handshake_replay_has_exactly_one_winner(self):
        args=("9"*32,"e"*64,"f"*64,"8"*32)
        ctx=multiprocessing.get_context("spawn" if os.name == "nt" else "fork")
        queue=ctx.Queue()
        processes=[ctx.Process(target=_multi_consume,args=(str(self.path),args,queue)) for _ in range(8)]
        for process in processes: process.start()
        for process in processes: process.join(20)
        self.assertTrue(all(process.exitcode==0 for process in processes))
        outcomes=[queue.get(timeout=5) for _ in processes]
        self.assertEqual(outcomes.count(True),1,outcomes)
        self.assertEqual(outcomes.count(False),7,outcomes)

    def test_ticket_registration_is_unique_by_ticket_request_and_nonce(self):
        self.ledger.register_issued_ticket(self.ticket)
        with self.assertRaises(sqlite3.IntegrityError): self.ledger.register_issued_ticket(self.ticket)
        other=make_claims(ticket_id="5"*32,nonce="d"*64)
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.register_issued_ticket(make_ticket(other,self.keys))

    def test_expired_and_not_yet_valid_tickets_are_rejected(self):
        self.ledger.register_issued_ticket(self.ticket)
        for timestamp in (999,1120):
            with self.subTest(now=timestamp),self.assertRaises(AuthorizationError):
                self.clock.value=timestamp
                self.verifier.verify_and_consume(self.ticket,self.binding)
        self.clock.value=1010

    def test_persisted_utc_clock_rollback_fails_closed(self):
        self.ledger.register_issued_ticket(self.ticket)
        self.verifier.verify_and_consume(self.ticket,self.binding)
        second_claims=make_claims(ticket_id="5"*32,request_id="6"*32,nonce="d"*64)
        second=make_ticket(second_claims,self.keys)
        self.ledger.register_issued_ticket(second)
        self.clock.value=1009
        with self.assertRaises(AuthorizationError):
            self.verifier.verify_and_consume(second,make_binding(second_claims))

    def test_ticket_lifetime_is_bounded_to_five_minutes(self):
        with self.assertRaises(AuthorizationError): make_claims(expires_at=1301)

    def test_ticket_audience_and_nonce_shape_are_strict(self):
        for changes in ({"audience":"Gateway"},{"nonce":"bad"}):
            with self.subTest(changes=changes),self.assertRaises(AuthorizationError): make_claims(**changes)

    def test_authenticated_context_mismatch_is_rejected(self):
        self.ledger.register_issued_ticket(self.ticket)
        for changes in ({"gateway_pid":9999},{"guardian_pid":9999},
                        {"guardian_instance_id":"e"*32},{"owner_generation":8}):
            wrong=AuthorizationBinding(**{**self.binding.__dict__,**changes})
            with self.subTest(changes=changes),self.assertRaises(AuthorizationError):
                self.verifier.verify_and_consume(self.ticket,wrong)

    def test_invalid_signature_and_unknown_or_revoked_key_fail_closed(self):
        self.ledger.register_issued_ticket(self.ticket)
        bad=SignedAuthorizationTicket(self.ticket.claims,self.ticket.key_id,b"forged")
        with self.assertRaises(AuthorizationError): self.verifier.verify_and_consume(bad,self.binding)
        self.keys.statuses[self.ticket.key_id]=KeyStatus.UNKNOWN
        with self.assertRaises(AuthorizationError): self.verifier.verify_and_consume(self.ticket,self.binding)
        self.keys.statuses[self.ticket.key_id]=KeyStatus.REVOKED
        with self.assertRaises(AuthorizationError): self.verifier.verify_and_consume(self.ticket,self.binding)

    def test_ticket_revocation_blocks_consumption(self):
        self.ledger.register_issued_ticket(self.ticket)
        self.ledger.revoke_ticket(self.ticket.claims.ticket_id,"APPROVAL_WITHDRAWN")
        with self.assertRaises(AuthorizationError): self.verifier.verify_and_consume(self.ticket,self.binding)

    def test_key_revocation_blocks_consumption_even_if_provider_says_verify_only(self):
        self.ledger.register_issued_ticket(self.ticket)
        self.keys.statuses[self.ticket.key_id]=KeyStatus.VERIFY_ONLY
        self.ledger.revoke_key(self.ticket.key_id,"KEY_COMPROMISED")
        with self.assertRaises(AuthorizationError): self.verifier.verify_and_consume(self.ticket,self.binding)

    def test_request_id_cannot_be_registered_for_two_tickets(self):
        self.ledger.register_issued_ticket(self.ticket)
        other_claims=make_claims(ticket_id="5"*32,nonce="d"*64)
        other=make_ticket(other_claims,self.keys)
        with self.assertRaises(sqlite3.IntegrityError):
            self.ledger.register_issued_ticket(other)

    def test_ledger_requires_ticket_registration_before_consumption(self):
        with self.assertRaises(AuthorizationError): self.verifier.verify_and_consume(self.ticket,self.binding)

    def test_key_provider_exceptions_fail_closed(self):
        self.ledger.register_issued_ticket(self.ticket)
        class Broken(FakeKeys):
            def verify(self,*args): raise KeyboardInterrupt()
        with self.assertRaises(AuthorizationError):
            GuardianTicketVerifier(self.ledger,Broken()).verify_and_consume(self.ticket,self.binding)

    def test_append_only_audit_and_replay_tables_reject_update_and_delete(self):
        self.ledger.register_issued_ticket(self.ticket)
        with closing(sqlite3.connect(self.path)) as db:
            with self.assertRaises(sqlite3.IntegrityError): db.execute("UPDATE guardian_authorization_events SET event_type='X'")
            with self.assertRaises(sqlite3.IntegrityError): db.execute("DELETE FROM guardian_authorization_events")
            with self.assertRaises(sqlite3.IntegrityError): db.execute("UPDATE guardian_issued_tickets SET key_id='changed'")
            with self.assertRaises(sqlite3.IntegrityError): db.execute("DELETE FROM guardian_issued_tickets")

    def test_dropped_trigger_and_deleted_consumption_fences_ledger_before_replay(self):
        self.ledger.register_issued_ticket(self.ticket)
        self.assertEqual(self.verifier.verify_and_consume(self.ticket,self.binding),TicketConsumeResult.CONSUMED)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TRIGGER guardian_ticket_consumptions_no_delete")
            db.execute("DELETE FROM guardian_ticket_consumptions")
            db.commit()
        with self.assertRaises(AuthorizationError):
            self.verifier.verify_and_consume(self.ticket,self.binding)

    def test_reopen_missing_trigger_fails_closed_without_reprovisioning(self):
        args=("1"*32,"a"*64,"b"*64,"2"*32)
        self.assertTrue(self.ledger.consume_once(*args))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DROP TRIGGER guardian_handshake_replays_no_delete")
            db.execute("DELETE FROM guardian_handshake_replays")
            db.commit()
        with self.assertRaisesRegex(AuthorizationError, "trigger set mismatch"):
            GuardianAuthorizationLedger(self.path, clock=self.clock)
        with closing(sqlite3.connect(self.path)) as db:
            names={row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}
            self.assertNotIn("guardian_handshake_replays_no_delete", names)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM guardian_handshake_replays").fetchone()[0],0)

    def test_each_missing_required_trigger_fails_closed_on_reopen(self):
        for index, name in enumerate(GuardianAuthorizationLedger._TRIGGER_SPECS):
            candidate=self.path.parent/f"missing-trigger-{index}.sqlite3"
            GuardianAuthorizationLedger(candidate, clock=self.clock)
            with closing(sqlite3.connect(candidate)) as db:
                db.execute(f"DROP TRIGGER {name}")
                db.commit()
            with self.subTest(trigger=name), self.assertRaisesRegex(
                AuthorizationError, "trigger set mismatch"):
                GuardianAuthorizationLedger(candidate, clock=self.clock)
            with closing(sqlite3.connect(candidate)) as db:
                remaining={row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'")}
                self.assertNotIn(name, remaining)

    @unittest.skipUnless(os.name == "nt", "Windows file-sharing semantics required")
    def test_database_path_cannot_be_replaced_while_ledger_is_open(self):
        replacement=self.path.parent/"replacement.sqlite3"
        GuardianAuthorizationLedger(replacement,clock=self.clock).close()
        original_identity=(self.path.stat().st_dev,self.path.stat().st_ino)
        with self.assertRaises((PermissionError,OSError)):
            os.replace(replacement,self.path)
        self.assertEqual((self.path.stat().st_dev,self.path.stat().st_ino),original_identity)
        self.assertTrue(self.ledger.consume_once("1"*32,"a"*64,"b"*64,"2"*32))

    def test_close_waits_for_inflight_ledger_lock_and_prevents_reopen(self):
        started=threading.Event(); finished=threading.Event()
        def close_ledger():
            started.set()
            self.ledger.close()
            finished.set()
        with self.ledger._lock:
            worker=threading.Thread(target=close_ledger)
            worker.start()
            self.assertTrue(started.wait(1))
            self.assertFalse(finished.wait(0.05))
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertTrue(finished.is_set())
        with self.assertRaisesRegex(AuthorizationError, "ledger is closed"):
            self.ledger.consume_once("1"*32,"a"*64,"b"*64,"2"*32)

    def test_concurrent_ledger_close_serializes_blocked_path_pin_release(self):
        entered=threading.Event(); release=threading.Event()
        first_done=threading.Event(); second_done=threading.Event()
        second_attempting_lock=threading.Event()
        real_pin=self.ledger._path_pin
        class ObservableRLock:
            def __init__(self): self._lock=threading.RLock()
            def __enter__(self):
                if threading.current_thread().name == "second-close":
                    second_attempting_lock.set()
                self._lock.acquire()
                return self
            def __exit__(self, exc_type, exc, tb):
                self._lock.release()
        self.ledger._lock=ObservableRLock()
        class BlockingPin:
            def __init__(self, wrapped):
                self.wrapped=wrapped
                self.calls=0
                self.guard=threading.Lock()
            def close(self):
                with self.guard:
                    self.calls+=1
                    call=self.calls
                if call==1:
                    entered.set()
                    if not release.wait(2):
                        raise RuntimeError("test release gate timed out")
                    self.wrapped.close()
                else:
                    raise AssertionError("path pin close invoked more than once")
        fake_pin=BlockingPin(real_pin)
        self.ledger._path_pin=fake_pin
        errors=[]
        def close_and_mark(event):
            try:
                self.ledger.close()
            except BaseException as exc:
                errors.append(exc)
            finally:
                event.set()
        first=threading.Thread(target=close_and_mark,args=(first_done,),name="first-close")
        second=threading.Thread(target=close_and_mark,args=(second_done,),name="second-close")
        first.start()
        self.assertTrue(entered.wait(1))
        second.start()
        self.assertTrue(second_attempting_lock.wait(1), "second close never attempted the ledger lock")
        self.assertFalse(first_done.is_set())
        self.assertFalse(second_done.is_set())
        release.set()
        first.join(2); second.join(2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors,[])
        self.assertEqual(fake_pin.calls,1)
        self.assertIsNone(self.ledger._path_pin)
        self.assertIsNone(real_pin.handle)

    def test_ledger_close_failure_preserves_pin_and_retries_successfully(self):
        real_pin=self.ledger._path_pin
        class FailOncePin:
            def __init__(self, wrapped):
                self.wrapped=wrapped
                self.calls=0
            @property
            def handle(self): return self.wrapped.handle
            def close(self):
                self.calls+=1
                if self.calls==1:
                    raise AuthorizationError("injected path pin close failure")
                self.wrapped.close()
        fake_pin=FailOncePin(real_pin)
        self.ledger._path_pin=fake_pin
        with self.assertRaisesRegex(AuthorizationError, "injected path pin close failure"):
            self.ledger.close()
        self.assertTrue(self.ledger._closed)
        self.assertIs(self.ledger._path_pin, fake_pin)
        self.assertIsNotNone(real_pin.handle)
        self.assertEqual(fake_pin.calls,1)
        self.ledger.close()
        self.assertEqual(fake_pin.calls,2)
        self.assertIsNone(self.ledger._path_pin)
        self.assertIsNone(real_pin.handle)

    def test_path_pin_closehandle_failure_is_reported_and_retryable(self):
        class FakeKernel32:
            def __init__(self): self.results=[0,1]; self.calls=[]
            def CloseHandle(self, handle):
                self.calls.append(handle)
                return self.results.pop(0)
        pin=object.__new__(_WindowsDatabasePathPin)
        pin._lock=threading.RLock()
        pin._kernel32=FakeKernel32()
        pin.handle=12345
        with self.assertRaisesRegex(AuthorizationError, "CloseHandle failed"):
            pin.close()
        self.assertEqual(pin.handle,12345)
        pin.close()
        self.assertIsNone(pin.handle)
        self.assertEqual(pin._kernel32.calls,[12345,12345])

    def test_preexisting_empty_database_is_not_treated_as_new(self):
        candidate=self.path.parent/"preexisting-empty.sqlite3"
        candidate.touch()
        with self.assertRaisesRegex(AuthorizationError, "trigger set mismatch"):
            GuardianAuthorizationLedger(candidate, clock=self.clock)
        with closing(sqlite3.connect(candidate)) as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'").fetchone()[0],0)

    def test_ledger_owned_sqlite_connection_denies_schema_mutation(self):
        with closing(self.ledger._connect()) as db:
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("DROP TRIGGER guardian_ticket_consumptions_no_delete")

    def test_request_cannot_supply_a_clock_override(self):
        import inspect
        self.assertNotIn("now",inspect.signature(self.verifier.verify_and_consume).parameters)
        self.assertNotIn("now",inspect.signature(self.ledger.consume_ticket).parameters)
        self.assertNotIn("now",inspect.signature(self.ledger.revoke_ticket).parameters)
        self.assertNotIn("now",inspect.signature(self.ledger.revoke_key).parameters)

    def test_same_name_malicious_trigger_definition_is_rejected_at_startup(self):
        for index, (name, spec) in enumerate(GuardianAuthorizationLedger._TRIGGER_SPECS.items()):
            table, operation, _message = spec
            candidate = self.path.parent / f"malicious-trigger-{index}.sqlite3"
            with closing(sqlite3.connect(self.path)) as source, closing(sqlite3.connect(candidate)) as target:
                source.backup(target)
            with closing(sqlite3.connect(candidate)) as db:
                db.execute(f"DROP TRIGGER {name}")
                db.execute(
                    f"CREATE TRIGGER {name} BEFORE {operation} ON {table} "
                    "BEGIN SELECT 1; END"
                )
                db.commit()
            with self.subTest(trigger=name), self.assertRaisesRegex(
                AuthorizationError, "trigger definition mismatch"
            ):
                GuardianAuthorizationLedger(candidate, clock=self.clock)

    def test_ledger_owned_connection_denies_all_pragma_statements(self):
        statements = (
            "PRAGMA foreign_keys=OFF",
            "PRAGMA synchronous=OFF",
            "PRAGMA user_version=9",
            "PRAGMA trusted_schema=ON",
            "PRAGMA locking_mode=EXCLUSIVE",
            "PRAGMA journal_mode=OFF",
            "PRAGMA writable_schema=ON",
            "PRAGMA foreign_keys",
        )
        with closing(self.ledger._connect()) as db:
            for statement in statements:
                with self.subTest(statement=statement), self.assertRaises(sqlite3.DatabaseError):
                    db.execute(statement)

    def test_no_private_key_export_or_os_crypto_implementation_is_present(self):
        import xg_platform.guardian_authorization as m
        self.assertFalse(hasattr(m,"export_private_key"))
        self.assertFalse(hasattr(m,"CryptProtectData"))
        self.assertFalse(hasattr(m,"NCryptSignHash"))

if __name__=="__main__": unittest.main()

