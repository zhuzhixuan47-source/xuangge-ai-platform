import sqlite3
import tempfile
import threading
import unittest
import hashlib
import time
from pathlib import Path

from xg_platform.guardian_authorization import (
    AuthorizationBinding, AuthorizationTicketClaims, GuardianAuthorizationLedger,
    KeyStatus, SignedAuthorizationTicket, canonical_ticket_claims,
)
from xg_platform.guardian_composition_root import (
    GuardianCompositionError, GuardianCompositionRoot,
    CompositionReadiness, FakeRecoveryFenceProofProvider,
)
from xg_platform.guardian_dispatcher import GuardianDispatcherState
from xg_platform.guardian_authenticated_session import (
    GuardianSessionAuthority, PeerIdentity,
)
from xg_platform.guardian_ledger import GuardianLedger
from xg_platform.guardian_owner_fence import GuardianOwnerThreadFence
from xg_platform.guardian_recovery_supervisor import GuardianRecoverySupervisor as DispatchRecoverySupervisor
from xg_platform.guardian_service_host import GuardianListenerState, GuardianServiceHostError
from xg_platform.guardian_runtime import (
    GuardianRecoveryReport, GuardianRecoverySupervisor as ResourceRecoverySupervisor,
    GuardianRuntimeState,
)


class Guard:
    was_abandoned=False
    def __init__(self): self.owner=None;self.released=False;self.lost=False
    def bind(self): self.owner=threading.get_ident()
    def assert_owned_by_current_thread(self):
        if self.owner!=threading.get_ident() or self.released or self.lost: raise RuntimeError("guard ownership mismatch")
    def release(self): self.assert_owned_by_current_thread();self.released=True


class Record:
    def __init__(self,generation=7):
        self.owner_generation=generation
        self.owner_instance_id="b"*32
        self.guardian_instance_id="a"*32 if generation==7 else "d"*32


class Generation:
    def __init__(self,generation=7): self.record=Record(generation)


class Listener:
    def __init__(self): self.started=[];self.stopped=0;self.stop_error=None;self.active=False
    @property
    def state(self): return GuardianListenerState.ACCEPTING if self.active else GuardianListenerState.STOPPED
    @property
    def accepting(self): return self.active
    @property
    def in_flight_connections(self): return 0
    def start(self,instance,generation): self.started.append((instance,generation));self.active=True
    def stop(self,timeout_seconds=5.0):
        self.stopped+=1
        if self.stop_error: raise self.stop_error
        self.active=False


class EmptyOSAdapter:
    def reconcile_closed_resources(self,request):
        raise AssertionError("no OS request should exist in empty-ledger test")


class FakeKeys:
    def key_status(self,key_id): return KeyStatus.ACTIVE
    def verify(self,key_id,canonical,signature): return signature == b"sig:"+canonical[:12]
    def sign(self,key_id,canonical): return b"sig:"+canonical[:12]


def make_session(root, ticket):
    claims=ticket.claims
    peer=root._session_authority.open_offline_connection(
        peer_identity=PeerIdentity(claims.gateway_sid,claims.gateway_pid,
                                   claims.gateway_creation_filetime),
        connection_binding_id=claims.connection_binding_id)
    return root._session_authority.establish_offline_session(
        peer,session_id=claims.session_id)


def make_ticket(keys, *, owner_generation=7, issued_at=None):
    payload=b'{"action":"read","target":"project"}'
    now=int(time.time()) if issued_at is None else issued_at
    claims=AuthorizationTicketClaims(
        ticket_id="1"*32,request_id="2"*32,issuer_id="approval-authority",
        audience="XGPlatformGuardian",gateway_sid="S-1-5-80-1-2-3-4-5",
        gateway_pid=4242,gateway_creation_filetime=123456789,
        guardian_sid="S-1-5-80-9-8-7-6-5",guardian_pid=5252,
        guardian_creation_filetime=987654321,guardian_instance_id="a"*32,
        owner_generation=owner_generation,session_id="3"*32,
        connection_binding_id="4"*32,operation="CREATE_REQUEST",
        handler_id="read_project",capability="project.read",
        payload_sha256=hashlib.sha256(payload).hexdigest(),
        policy_fingerprint="b"*64,resource_type="project",
        resource_id="project:alpha",issued_at=now,expires_at=now+120,nonce="c"*64)
    ticket=SignedAuthorizationTicket(claims,"approval-key-v1",
        keys.sign("approval-key-v1",canonical_ticket_claims(claims)))
    binding=AuthorizationBinding(**{name:getattr(claims,name)
        for name in AuthorizationBinding.__dataclass_fields__})
    return ticket,binding,payload


class SequenceResourceSupervisor(ResourceRecoverySupervisor):
    def __init__(self,ledger):
        super().__init__(ledger,EmptyOSAdapter())
        self.reports=[
            GuardianRecoveryReport(0,0,1,1,GuardianRuntimeState.RECOVERY_ONLY),
            GuardianRecoveryReport(0,0,0,0,GuardianRuntimeState.READY),
        ]
        self.stops=0
    def start(self): return self.reports.pop(0)
    def retry_reconciliation(self): return self.reports.pop(0)
    def stop_accepting(self): self.stops+=1


class GuardianCompositionRootTests(unittest.TestCase):
    def build(self,td,resource_supervisor_type=ResourceRecoverySupervisor,proof_provider=None,generation=7,handler=None):
        auth=GuardianAuthorizationLedger(Path(td)/"authorization.sqlite3")
        guardian=GuardianLedger(Path(td)/"guardian.sqlite3")
        dispatch_supervisor=DispatchRecoverySupervisor(auth)
        guard=Guard()
        self._last_guard=guard
        def acquire_guard(): guard.bind();return guard
        def acquire_generation(owner_guard):
            if getattr(owner_guard,"_guard",None) is not guard: raise AssertionError("guard identity changed")
            return Generation(generation)
        owner_fence=GuardianOwnerThreadFence(
            acquire_guard=acquire_guard,acquire_generation=acquire_generation,
            mark_release_intent=lambda result:None,
            dispatch_handlers={"read_project":handler or (lambda payload:payload)},
            claim_dispatch_intent=auth.claim_dispatch_intent,
            start_dispatch_intent=auth.start_dispatch_intent,
            complete_dispatch_intent=auth.complete_dispatch_intent,
            command_timeout=1.0,shutdown_timeout=1.0)
        resource=resource_supervisor_type(guardian) if resource_supervisor_type is SequenceResourceSupervisor else resource_supervisor_type(guardian,EmptyOSAdapter())
        listener=Listener()
        guardian_identity=PeerIdentity("S-1-5-80-9-8-7-6-5",5252,987654321)
        session_authority=GuardianSessionAuthority(
            guardian_identity=guardian_identity,
            guardian_instance_id="a"*32 if generation==7 else "d"*32,
            owner_generation=generation)
        root=GuardianCompositionRoot(
            owner_fence=owner_fence,authorization_ledger=auth,guardian_ledger=guardian,
            dispatch_supervisor=dispatch_supervisor,resource_supervisor=resource,
            listener=listener,key_provider=FakeKeys(),
            proof_provider=proof_provider or FakeRecoveryFenceProofProvider(),
            session_authority=session_authority)
        return root,owner_fence,auth,guardian,listener,resource

    def test_listener_waits_for_dispatch_and_resource_readiness_and_shares_exact_owner_thread(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td,SequenceResourceSupervisor)
            first=root.start()
            self.assertEqual(first.state.value,"RECOVERY_ONLY")
            self.assertEqual(root.readiness,CompositionReadiness.READY)
            self.assertIsNotNone(root.dispatcher)
            self.assertIs(root._owner_fence.owner_thread,fence.owner_thread)
            self.assertFalse(hasattr(root.dispatcher,"owner_thread"))
            self.assertEqual(listener.started,[])
            second=root.retry_recovery()
            self.assertTrue(second.accepting_requests)
            self.assertEqual(listener.started,[("a"*32,7)])
            self.assertEqual(root.dispatcher.state,GuardianDispatcherState.READY)
            # P0-F: composition report exposes the listener accept surface.
            composed=root.report()
            self.assertEqual(composed.listener_state,GuardianListenerState.ACCEPTING)
            self.assertTrue(composed.listener_accepting)
            self.assertTrue(composed.accepting_requests)
            root.stop(timeout_seconds=2.0)
            self.assertEqual(listener.stopped,1)
            self.assertEqual(fence.state.value,"STOPPED")
            auth.close()

    def test_public_dispatcher_cannot_bypass_host_gate_during_resource_recovery(self):
        entered = threading.Event()
        release = threading.Event()
        called = []

        class BlockingResourceSupervisor(ResourceRecoverySupervisor):
            def start(self):
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("test resource supervisor release timed out")
                return GuardianRecoveryReport(0, 0, 0, 0, GuardianRuntimeState.READY)

        with tempfile.TemporaryDirectory() as td:
            root, fence, auth, guardian, listener, resource = self.build(
                td, resource_supervisor_type=BlockingResourceSupervisor,
                handler=lambda payload: called.append(payload) or payload,
            )
            ticket, binding, payload = make_ticket(FakeKeys())
            auth.register_issued_ticket(ticket)
            errors = []
            final_state = []

            def start_root():
                try:
                    root.start()
                except Exception as exc:
                    errors.append(exc)

            thread = threading.Thread(target=start_root)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                self.assertEqual(root.state.value, "RECOVERING")
                public_dispatcher = root.dispatcher
                self.assertIsNotNone(public_dispatcher)
                self.assertEqual(public_dispatcher.state, GuardianDispatcherState.RECOVERY_ONLY)
                with self.assertRaises(GuardianCompositionError):
                    public_dispatcher.dispatch(ticket, make_session(root, ticket), payload)
                self.assertEqual(called, [])
            finally:
                release.set()
                thread.join(3)
                if not thread.is_alive():
                    final_state.append(root.state.value)
                    try:
                        root.stop()
                    except Exception:
                        pass
                    auth.close()
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(final_state, ["READY"])

    def test_public_dispatcher_rejects_quarantine_before_host_callback_completes(self):
        entered = threading.Event()
        release = threading.Event()
        called = []

        with tempfile.TemporaryDirectory() as td:
            root, fence, auth, guardian, listener, resource = self.build(
                td, handler=lambda payload: called.append(payload) or payload,
            )
            ticket, binding, payload = make_ticket(FakeKeys())
            auth.register_issued_ticket(ticket)
            self.assertTrue(root.start().accepting_requests)
            public_dispatcher = root.dispatcher
            original_callback = resource._fence_callback

            def delayed_callback():
                entered.set()
                if not release.wait(3):
                    raise TimeoutError("test callback release timed out")
                original_callback()

            resource._fence_callback = delayed_callback
            latch_errors = []

            def latch():
                try:
                    resource.latch_quarantine_failure("concurrent dispatch admission test")
                except Exception as exc:
                    latch_errors.append(exc)

            thread = threading.Thread(target=latch)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                # The durable supervisor state is already FENCED, while the
                # callback has not yet updated Host.state. Admission must still fail.
                self.assertEqual(resource.state, GuardianRuntimeState.FENCED)
                with self.assertRaises(GuardianCompositionError):
                    public_dispatcher.dispatch(ticket, make_session(root, ticket), payload)
                self.assertEqual(called, [])
            finally:
                release.set()
                thread.join(3)
                auth.close()
            self.assertFalse(thread.is_alive())
            self.assertEqual(latch_errors, [])
            self.assertEqual(root.state.value, "FENCED")

    def test_guardian_migration_gate_with_unclosed_resource_never_opens_listener(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            guardian.prepare(request_id="e"*32,handler_id="read_project",gateway_pid=4242,
                gateway_sid="S-1-5-80-1-2-3-4-5",arguments_sha256="a"*64,
                policy_fingerprint="b"*64)
            report=root.start()
            self.assertEqual(report.state.value,"RECOVERY_ONLY")
            self.assertFalse(report.accepting_requests)
            self.assertEqual(listener.started,[])
            self.assertEqual(root.dispatcher.state.value,"RECOVERY_ONLY")
            quarantined=guardian.non_closed_requests()
            self.assertEqual(len(quarantined),1)
            self.assertEqual(quarantined[0].state.value,"UNKNOWN_QUARANTINED")
            db=guardian._connect()
            try:
                self.assertEqual(db.execute("SELECT value FROM guardian_meta WHERE key='migration_reconciliation_required'").fetchone()[0],"1")
            finally:
                db.close()
            root.stop()
            auth.close()

    def test_persisted_guardian_quarantine_latch_blocks_composition_before_dispatch_ready(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            guardian.latch_quarantine_fence("injected durable quarantine")
            # Reconstruct the supervisor as a fresh process would: it must read
            # the already-persisted latch before Host acquires an Owner Lease.
            resource=ResourceRecoverySupervisor(guardian,EmptyOSAdapter())
            session_authority=GuardianSessionAuthority(
                guardian_identity=PeerIdentity("S-1-5-80-9-8-7-6-5",5252,987654321),
                guardian_instance_id="a"*32,owner_generation=7)
            root=GuardianCompositionRoot(owner_fence=fence,authorization_ledger=auth,
                guardian_ledger=guardian,dispatch_supervisor=DispatchRecoverySupervisor(auth),
                resource_supervisor=resource,listener=listener,key_provider=FakeKeys(),
                proof_provider=FakeRecoveryFenceProofProvider(),
                session_authority=session_authority)
            with self.assertRaises(GuardianServiceHostError):
                root.start()
            self.assertEqual(root.state.value,"FENCED")
            self.assertIsNone(root.dispatcher)
            self.assertEqual(listener.started,[])
            self.assertEqual(resource.state.value,"FENCED")
            auth.close()

    def test_auth_schema_failure_with_guardian_quarantine_fences_both_gates(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            db=sqlite3.connect(Path(td)/"authorization.sqlite3")
            try:
                db.execute("UPDATE guardian_authorization_meta SET value='99' WHERE key='schema_version'")
                db.commit()
            finally:
                db.close()
            from xg_platform.guardian_authorization import AuthorizationError
            with self.assertRaises(AuthorizationError):
                auth.verify_integrity()
            guardian.latch_quarantine_fence("simultaneous authorization schema failure")
            resource=ResourceRecoverySupervisor(guardian,EmptyOSAdapter())
            session_authority=GuardianSessionAuthority(
                guardian_identity=PeerIdentity("S-1-5-80-9-8-7-6-5",5252,987654321),
                guardian_instance_id="a"*32,owner_generation=7)
            root=GuardianCompositionRoot(owner_fence=fence,authorization_ledger=auth,
                guardian_ledger=guardian,dispatch_supervisor=DispatchRecoverySupervisor(auth),
                resource_supervisor=resource,listener=listener,key_provider=FakeKeys(),
                proof_provider=FakeRecoveryFenceProofProvider(),
                session_authority=session_authority)
            with self.assertRaises(GuardianServiceHostError):
                root.start()
            self.assertEqual(root.state.value,"FENCED")
            self.assertEqual(root.readiness,CompositionReadiness.FENCED)
            self.assertEqual(resource.state.value,"FENCED")
            self.assertIsNone(root.dispatcher)
            self.assertEqual(listener.started,[])
            auth.close()

    def test_invalid_proof_binding_never_starts_listener(self):
        class WrongProof(FakeRecoveryFenceProofProvider):
            def create(self,lease):
                proof=super().create(lease)
                from xg_platform.guardian_recovery_supervisor import RecoveryFenceProof
                return RecoveryFenceProof("f"*32,proof.owner_generation,proof.evidence_sha256)
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td,proof_provider=WrongProof())
            with self.assertRaises(GuardianServiceHostError):
                root.start()
            self.assertEqual(listener.started,[])
            self.assertEqual(root.state.value,"FAILED")
            root.stop()
            auth.close()


    def test_end_to_end_ticket_dispatch_runs_and_completes_on_composed_owner_thread(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            keys=FakeKeys()
            ticket,binding,payload=make_ticket(keys)
            auth.register_issued_ticket(ticket)
            report=root.start()
            self.assertTrue(report.accepting_requests)
            owner_id=fence.owner_thread.owner_thread_ident
            submission=root.dispatch(ticket,make_session(root,ticket),payload)
            self.assertEqual(submission.result.value,"NEW_PREPARED")
            self.assertEqual(submission.future.result(2),payload)
            intent=auth.get_dispatch_intent(ticket.claims.request_id)
            self.assertEqual(intent[11],"COMPLETED")
            self.assertEqual(fence.owner_thread.owner_thread_ident,owner_id)
            root.stop()
            auth.close()

    def test_composition_root_rejects_caller_supplied_binding_before_ticket_consumption(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            ticket,binding,payload=make_ticket(FakeKeys())
            auth.register_issued_ticket(ticket)
            self.assertTrue(root.start().accepting_requests)
            with self.assertRaises(Exception):
                root.dispatch(ticket,binding,payload)
            self.assertIsNone(auth.get_dispatch_intent(ticket.claims.request_id))
            root.stop()
            auth.close()

    def test_running_intent_is_quarantined_on_restart_and_never_starts_listener(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td,generation=8)
            keys=FakeKeys()
            ticket,binding,payload=make_ticket(keys,owner_generation=7)
            auth.register_issued_ticket(ticket)
            from xg_platform.guardian_authorization import DispatchPrepareResult
            self.assertIs(auth.prepare_dispatch(ticket,binding,keys),DispatchPrepareResult.NEW_PREPARED)
            intent=auth.get_dispatch_intent(ticket.claims.request_id)
            digest=intent[4]
            self.assertTrue(auth.claim_dispatch_intent(ticket.claims.request_id,7,digest))
            self.assertTrue(auth.start_dispatch_intent(ticket.claims.request_id,7,digest))
            report=root.start()
            self.assertFalse(report.accepting_requests)
            self.assertEqual(root.readiness,CompositionReadiness.RECOVERY_ONLY)
            self.assertEqual(listener.started,[])
            recovered=auth.get_dispatch_intent(ticket.claims.request_id)
            self.assertEqual(recovered[11],"UNKNOWN_QUARANTINED")
            self.assertIsNone(root.dispatcher)
            with self.assertRaises(GuardianCompositionError):
                root.dispatch(ticket,make_session(root,ticket),payload)
            root.stop()
            auth.close()

    def test_guard_loss_during_handler_fences_host_and_preserves_running_intent(self):
        entered=threading.Event()
        release=threading.Event()
        def blocked_handler(payload):
            entered.set()
            if not release.wait(3): raise TimeoutError("test handler release timed out")
            return payload
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td,handler=blocked_handler)
            keys=FakeKeys()
            ticket,binding,payload=make_ticket(keys)
            auth.register_issued_ticket(ticket)
            self.assertTrue(root.start().accepting_requests)
            session=make_session(root,ticket)
            submission=root.dispatch(ticket,session,payload)
            self.assertTrue(entered.wait(2))
            self._last_guard.lost=True
            release.set()
            with self.assertRaises(Exception):
                submission.future.result(2)
            self.assertEqual(root.state.value,"FENCED")
            self.assertEqual(root.readiness,CompositionReadiness.FENCED)
            self.assertEqual(listener.stopped,1)
            self.assertEqual(auth.get_dispatch_intent(ticket.claims.request_id)[11],"RUNNING")
            with self.assertRaises(GuardianCompositionError):
                root.dispatch(ticket,session,payload)
            auth.close()

    def test_runtime_callback_raises_after_host_fence_but_latch_is_still_durable(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            self.assertTrue(root.start().accepting_requests)
            original=root._host.owner_fence_lost
            def notify_then_raise():
                original()
                raise RuntimeError("post-fence notification failure")
            resource._fence_callback=notify_then_raise
            with self.assertRaisesRegex(Exception, "callback failed; durable quarantine latch was persisted"):
                resource.latch_quarantine_failure("runtime callback raised after host fenced")
            self.assertEqual(root.state.value,"FENCED")
            self.assertEqual(root.readiness,CompositionReadiness.FENCED)
            self.assertEqual(resource.state,GuardianRuntimeState.FENCED)
            self.assertEqual(listener.stopped,1)
            self.assertTrue(guardian.quarantine_fence_active())
            ticket,binding,payload=make_ticket(FakeKeys())
            with self.assertRaises(GuardianCompositionError):
                root.dispatch(ticket,make_session(root,ticket),payload)
            auth.close()
    def test_runtime_quarantine_latch_fences_host_dispatch_gate_and_listener(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            keys=FakeKeys()
            ticket,binding,payload=make_ticket(keys)
            auth.register_issued_ticket(ticket)
            self.assertTrue(root.start().accepting_requests)
            dispatcher=root.dispatcher
            self.assertEqual(root.readiness,CompositionReadiness.READY)
            resource.latch_quarantine_failure("runtime quarantine while serving")
            self.assertEqual(root.state.value,"FENCED")
            self.assertEqual(root.readiness,CompositionReadiness.FENCED)
            self.assertEqual(resource.state,GuardianRuntimeState.FENCED)
            self.assertEqual(dispatcher.state,GuardianDispatcherState.RECOVERY_ONLY)
            self.assertEqual(listener.stopped,1)
            self.assertIsNotNone(root._host._lease)
            with self.assertRaises(GuardianCompositionError):
                root.dispatch(ticket,make_session(root,ticket),payload)
            auth.close()

    def test_runtime_quarantine_listener_stop_unconfirmed_retains_owner_lease(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            self.assertTrue(root.start().accepting_requests)
            listener.stop_error=RuntimeError("listener still accepting")
            resource.latch_quarantine_failure("runtime quarantine and listener stop failure")
            self.assertEqual(root.state.value,"FENCED")
            self.assertEqual(root.readiness,CompositionReadiness.FENCED)
            self.assertEqual(listener.stopped,1)
            self.assertTrue(root._host.report().listener_started)
            self.assertIsNotNone(root._host._lease)
            self.assertIsNotNone(root._host._lease)
            auth.close()

    def test_owner_fence_loss_after_listener_start_fences_dispatcher(self):
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            keys=FakeKeys()
            ticket,binding,payload=make_ticket(keys)
            auth.register_issued_ticket(ticket)
            self.assertTrue(root.start().accepting_requests)
            dispatcher=root.dispatcher
            self.assertEqual(dispatcher.state,GuardianDispatcherState.READY)
            root.owner_fence_lost()
            self.assertEqual(root.readiness,CompositionReadiness.FENCED)
            self.assertEqual(dispatcher.state,GuardianDispatcherState.RECOVERY_ONLY)
            with self.assertRaises(GuardianCompositionError):
                root.dispatch(ticket,make_session(root,ticket),payload)
            self.assertEqual(listener.stopped,1)
            # A fence-loss notification must not release a possibly stale lease.
            # Close only the test ledger handle; deliberately retain the owner guard.
            auth.close()

    def test_n04_stop_then_start_is_explicit_one_shot_error_not_silent_stall(self):
        # G-04: CompositionRoot is one-shot. stop->start must fail closed
        # with a clear error, never stall in RECOVERY_ONLY/retry=False.
        with tempfile.TemporaryDirectory() as td:
            root,fence,auth,guardian,listener,resource=self.build(td)
            self.assertTrue(root.start().accepting_requests)
            self.assertFalse(root.one_shot_consumed)
            root.stop()
            self.assertTrue(root.one_shot_consumed)
            self.assertEqual(root.state.value,"STOPPED")
            self.assertEqual(root.readiness,CompositionReadiness.RECOVERY_ONLY)
            with self.assertRaisesRegex(GuardianCompositionError,"one-shot"):
                root.start()
            # State stays observable and unchanged after the rejected start.
            self.assertEqual(root.state.value,"STOPPED")
            self.assertEqual(listener.started,[("a"*32,7)])
            auth.close()


if __name__=="__main__":
    unittest.main()
