"""P0-G Guardian fault matrix: cross-component fault injection,
crash/restart simulation and UNKNOWN dispatch reconciliation.

Layers:
- Host/gate contract layer with fakes (runs everywhere).
- Durable ledger + full composition restart layer: the authorization
  ledger requires Windows file-identity pinning, so those tests are
  skipUnless(nt) and run in the Windows baseline, never silently pass
  on Linux.
Real process crash, SCM, TPM and real Named Pipe remain NOT TESTED (H2-D).
"""
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_guardian_composition_boundary import (
    FakeGate, FakeLease, FakeListener, FakeSupervisor, build,
)
from xg_platform.guardian_authorization import (
    AuthorizationBinding, AuthorizationError, AuthorizationTicketClaims,
    GuardianAuthorizationLedger, KeyStatus, SignedAuthorizationTicket,
    canonical_ticket_claims,
)
from xg_platform.guardian_composition_root import (
    CompositionReadiness, FakeRecoveryFenceProofProvider,
    GuardianCompositionError, GuardianCompositionRoot, _DispatchReadinessGate,
)
from xg_platform.guardian_ledger import GuardianLedger
from xg_platform.guardian_owner_fence import GuardianOwnerThreadFence
from xg_platform.guardian_recovery_supervisor import (
    GuardianRecoverySupervisor as DispatchRecoverySupervisor,
    RecoveryFenceProof, RecoverySupervisorState,
)
from xg_platform.guardian_runtime import (
    GuardianRecoverySupervisor as ResourceRecoverySupervisor,
)
from xg_platform.guardian_authenticated_session import (
    GuardianSessionAuthority, PeerIdentity,
)
from xg_platform.guardian_service_host import (
    GuardianServiceHostError, GuardianServiceHostState,
)

WINDOWS = os.name == "nt"
SID = "S-1-5-80-1-2-3-4-5"


class HostLifecycleFaultMatrixTests(unittest.TestCase):
    """State x fault matrix at the host contract layer (extends P0-F
    start/stop/fence subset matrices with retry/clear/concurrency cells)."""

    def test_retry_recovery_failure_matrix(self):
        # Each retry-path component failure: FAILED, gate revoked, lease
        # retained, stop still possible, retry from FAILED refused.
        cases = {
            "gate_retry": dict(gate=FakeGate([], ready=False,
                                             retry_error=RuntimeError("g"))),
            "supervisor_retry": dict(supervisor=FakeSupervisor(
                [], ready=False, retry_error=RuntimeError("s"))),
            "lease_assert": dict(lease=FakeLease()),
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                if name == "supervisor_retry":
                    kwargs["gate"] = FakeGate([], ready=True)
                if name == "gate_retry":
                    kwargs["supervisor"] = FakeSupervisor([], ready=True)
                host, lease, supervisor, gate, listener, events = build(**kwargs)
                if name == "lease_assert":
                    supervisor.ready = False
                    self.assertEqual(host.start().state,
                                     GuardianServiceHostState.RECOVERY_ONLY)
                    lease.assert_error = RuntimeError("stale lease")
                else:
                    self.assertEqual(host.start().state,
                                     GuardianServiceHostState.RECOVERY_ONLY)
                with self.assertRaises(GuardianServiceHostError):
                    host.retry_recovery()
                self.assertEqual(host.state, GuardianServiceHostState.FAILED)
                self.assertFalse(host.report().accepting_requests)
                self.assertFalse(lease.released)
                self.assertNotIn("listener_start", events)
                with self.assertRaises(GuardianServiceHostError):
                    host.retry_recovery()  # FAILED is not retryable
                if name == "lease_assert":
                    # Stop also cannot confirm release of a stale lease.
                    with self.assertRaises(GuardianServiceHostError):
                        host.stop()
                    self.assertEqual(host.state,
                                     GuardianServiceHostState.FAILED)
                    lease.assert_error = None
                self.assertEqual(host.stop().state,
                                 GuardianServiceHostState.STOPPED)

    def test_fence_from_every_host_state(self):
        # STOPPED (never started / clean stop): no-op, covered in P0-F.
        # RECOVERY_ONLY and FAILED: fence stops gate+supervisor, lease kept.
        for setup in ("recovery_only", "failed_start"):
            with self.subTest(setup=setup):
                events = []
                if setup == "recovery_only":
                    supervisor = FakeSupervisor(events, ready=False)
                    host, lease, supervisor, gate, listener, events = build(
                        supervisor=supervisor)
                    host.start()
                else:
                    gate = FakeGate(events, start_error=RuntimeError("g"))
                    host, lease, supervisor, gate, listener, events = build(
                        gate=gate)
                    with self.assertRaises(GuardianServiceHostError):
                        host.start()
                report = host.owner_fence_lost()
                self.assertEqual(report.state, GuardianServiceHostState.FENCED)
                self.assertTrue(report.fence_fully_confirmed)
                self.assertFalse(lease.released)
                self.assertFalse(report.accepting_requests)
                # Idempotent: second fence confirms without re-stopping.
                events.clear()
                report = host.owner_fence_lost()
                self.assertTrue(report.fence_fully_confirmed)
                self.assertEqual(events, [])

    def test_clear_quarantine_failure_keeps_fenced_and_retryable(self):
        events = []
        supervisor = FakeSupervisor(events)
        host, lease, supervisor, gate, listener, events = build(
            supervisor=supervisor)
        host.start()
        host.owner_fence_lost()
        host.reconcile_fenced_lease_after_audit(audit_record_id="audit-1")
        original = supervisor.clear_quarantine_fence_after_audit
        supervisor.clear_quarantine_fence_after_audit = (
            lambda audit_id: (_ for _ in ()).throw(RuntimeError("clear boom")))
        with self.assertRaises(RuntimeError):
            host.clear_quarantine_fence_after_audit(audit_record_id="audit-1")
        self.assertEqual(host.state, GuardianServiceHostState.FENCED)
        supervisor.clear_quarantine_fence_after_audit = original
        self.assertEqual(
            host.clear_quarantine_fence_after_audit(
                audit_record_id="audit-1").state,
            GuardianServiceHostState.STOPPED)

    def test_malformed_component_results_fail_closed(self):
        # Supervisor returning a non-report, gate returning non-bool:
        # startup fails closed, gate revoked, lease retained.
        events = []
        supervisor = FakeSupervisor(events)
        supervisor.start = lambda: object()
        host, lease, supervisor, gate, listener, events = build(
            supervisor=supervisor)
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertIn("gate_stop", events)
        self.assertFalse(lease.released)

        events = []
        gate = FakeGate(events)
        gate.start = lambda lease: "yes"
        host, lease, supervisor, gate, listener, events = build(gate=gate)
        with self.assertRaises(GuardianServiceHostError):
            host.start()
        self.assertEqual(host.state, GuardianServiceHostState.FAILED)
        self.assertIn("gate_stop", events)

    def test_concurrent_stop_and_fence_serialize_to_one_terminal_state(self):
        for _ in range(10):
            host, lease, supervisor, gate, listener, events = build()
            host.start()
            outcomes = {}

            def run(name, fn):
                try:
                    outcomes[name] = fn().state
                except Exception as exc:  # stop on FENCED raises by design
                    outcomes[name] = type(exc).__name__

            threads = [threading.Thread(target=run, args=("stop", host.stop)),
                       threading.Thread(target=run,
                                        args=("fence", host.owner_fence_lost))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
                self.assertFalse(t.is_alive())
            # Exactly one terminal state; never READY, never accepting.
            self.assertIn(host.state, (GuardianServiceHostState.STOPPED,
                                       GuardianServiceHostState.FENCED))
            self.assertFalse(host.report().accepting_requests)
            if host.state is GuardianServiceHostState.STOPPED:
                self.assertTrue(lease.released)
            else:
                self.assertFalse(lease.released)  # stale lease never released

    def test_double_stop_and_stop_after_fence(self):
        host, lease, supervisor, gate, listener, events = build()
        host.start()
        self.assertEqual(host.stop().state, GuardianServiceHostState.STOPPED)
        self.assertEqual(host.stop().state, GuardianServiceHostState.STOPPED)
        host2, lease2, *_ = build()
        host2.start()
        host2.owner_fence_lost()
        with self.assertRaises(GuardianServiceHostError):
            host2.stop()  # FENCED cannot be cleared by stop


class _FakeLedger:
    def __init__(self, *, verify_error=None):
        self.verify_error = verify_error

    def verify_integrity(self):
        if self.verify_error:
            raise self.verify_error
        return True


class _FakeDispatchSupervisor:
    def __init__(self, *, state=RecoverySupervisorState.READY,
                 reconcile_error=None, inspect_result=()):
        self._state = state
        self.reconcile_error = reconcile_error
        self.inspect_result = inspect_result

    @property
    def state(self):
        return self._state

    def reconcile_after_restart(self, proof):
        if self.reconcile_error:
            raise self.reconcile_error
        return None

    def inspect(self):
        return self.inspect_result


class _Guard:
    was_abandoned = False

    def __init__(self):
        self.owner = None
        self.released = False

    def bind(self):
        self.owner = threading.get_ident()

    def assert_owned_by_current_thread(self):
        if self.owner != threading.get_ident() or self.released:
            raise RuntimeError("guard mismatch")

    def release(self):
        self.assert_owned_by_current_thread()
        self.released = True


class _Generation:
    class record:
        owner_generation = 7
        owner_instance_id = "b" * 32
        guardian_instance_id = "a" * 32


def _acquired_owner_fence():
    guard = _Guard()

    def acquire_guard():
        guard.bind()
        return guard

    fence = GuardianOwnerThreadFence(
        acquire_guard=acquire_guard,
        acquire_generation=lambda owner_guard: _Generation(),
        mark_release_intent=lambda result: None,
        dispatch_handlers={"read_project": lambda payload: payload},
        claim_dispatch_intent=lambda *a: True,
        start_dispatch_intent=lambda *a: True,
        complete_dispatch_intent=lambda *a: True,
        command_timeout=1.0, shutdown_timeout=1.0)
    lease = fence.acquire()
    return fence, lease


class GateInternalFaultMatrixTests(unittest.TestCase):
    """Every gate-internal start failure: FENCED (or RECOVERY_ONLY for
    classified-unknown), dispatcher never published."""

    def build_gate(self, *, auth=None, guardian=None, supervisor=None,
                   proof_provider=None, session_authority=None):
        fence, lease = _acquired_owner_fence()
        self.addCleanup(lambda: lease.release())
        gate = _DispatchReadinessGate(
            owner_fence=fence,
            authorization_ledger=auth or _FakeLedger(),
            guardian_ledger=guardian or _FakeLedger(),
            dispatch_supervisor=supervisor or _FakeDispatchSupervisor(),
            key_provider=object(),
            proof_provider=proof_provider or FakeRecoveryFenceProofProvider(),
            session_authority=session_authority or GuardianSessionAuthority(
                guardian_identity=PeerIdentity(SID, 5252, 987654321),
                guardian_instance_id="a" * 32, owner_generation=7))
        return gate, lease

    def test_gate_start_fault_matrix(self):
        class BadProof:
            def create(self, lease):
                return RecoveryFenceProof("c" * 32, 7, "f" * 64)

        class ExplodingProof:
            def create(self, lease):
                raise RuntimeError("proof boom")

        cases = {
            "auth_integrity": dict(auth=_FakeLedger(
                verify_error=AuthorizationError("auth corrupt"))),
            "guardian_integrity": dict(guardian=_FakeLedger(
                verify_error=RuntimeError("guardian corrupt"))),
            "proof_explodes": dict(proof_provider=ExplodingProof()),
            "proof_wrong_binding": dict(proof_provider=BadProof()),
            "reconcile_raises": dict(supervisor=_FakeDispatchSupervisor(
                reconcile_error=AuthorizationError("reconcile boom"))),
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                gate, lease = self.build_gate(**kwargs)
                with self.assertRaises(BaseException):
                    gate.start(lease)
                self.assertEqual(gate.state, CompositionReadiness.FENCED)
                self.assertIsNone(gate.dispatcher)
                self.assertFalse(gate.retry(lease))

    def test_gate_recovery_only_cells_never_publish_dispatcher(self):
        for name, supervisor in {
            "supervisor_recovery_only": _FakeDispatchSupervisor(
                state=RecoverySupervisorState.RECOVERY_ONLY),
            "inspect_blockers": _FakeDispatchSupervisor(
                inspect_result=(("2" * 32, "d" * 32, 7,
                                 "UNKNOWN_QUARANTINED"),)),
        }.items():
            with self.subTest(case=name):
                gate, lease = self.build_gate(supervisor=supervisor)
                self.assertFalse(gate.start(lease))
                self.assertEqual(gate.state, CompositionReadiness.RECOVERY_ONLY)
                self.assertIsNone(gate.dispatcher)
                self.assertFalse(gate.retry(lease))  # never auto-replay


class FakeKeys:
    def key_status(self, key_id):
        return KeyStatus.ACTIVE

    def verify(self, key_id, canonical, signature):
        return signature == b"sig:" + canonical[:12]

    def sign(self, key_id, canonical):
        return b"sig:" + canonical[:12]


class Listener:
    def __init__(self):
        self.started = []
        self.stopped = 0
        self.active = False

    @property
    def state(self):
        from xg_platform.guardian_service_host import GuardianListenerState
        return (GuardianListenerState.ACCEPTING if self.active
                else GuardianListenerState.STOPPED)

    @property
    def accepting(self):
        return self.active

    @property
    def in_flight_connections(self):
        return 0

    def start(self, instance, generation):
        self.started.append((instance, generation))
        self.active = True

    def stop(self, timeout_seconds=5.0):
        self.stopped += 1
        self.active = False


class EmptyOSAdapter:
    def reconcile_closed_resources(self, request):
        raise AssertionError("no OS request should exist in empty-ledger test")


@unittest.skipUnless(WINDOWS, "authorization ledger requires Windows pinning")
class CrashRestartUnknownReconciliationTests(unittest.TestCase):
    """Process-crash simulation: abandon a composition without stop(),
    build a fresh CompositionRoot (new instance id, generation+1) over
    the same durable ledgers, and reconcile dispatch intents.

    A real process kill is NOT TESTED here (H2-D); abandonment preserves
    exactly the durable state a crash would leave behind.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.keys = FakeKeys()
        self._roots = []
        self.addCleanup(self._cleanup_roots)

    def _cleanup_roots(self):
        for root, auth, guardian in self._roots:
            try:
                root.stop()
            except Exception:
                pass
            for ledger in (auth, guardian):
                try:
                    ledger.close()
                except Exception:
                    pass

    def seed_intent(self, auth, index, target_state, *, generation=7,
                    instance="a" * 32):
        payload = f"payload-{index}".encode()
        now = int(time.time())
        claims = AuthorizationTicketClaims(
            ticket_id=f"{index + 1:032x}", request_id=f"{index + 10:032x}",
            issuer_id="approval-authority", audience="XGPlatformGuardian",
            gateway_sid=SID, gateway_pid=4242, gateway_creation_filetime=123456789,
            guardian_sid="S-1-5-80-9-8-7-6-5", guardian_pid=5252,
            guardian_creation_filetime=987654321,
            guardian_instance_id=instance, owner_generation=generation,
            session_id="3" * 32, connection_binding_id="4" * 32,
            operation="CREATE_REQUEST", handler_id="read_project",
            capability="project.read",
            payload_sha256=hashlib.sha256(payload).hexdigest(),
            policy_fingerprint="b" * 64, resource_type="project",
            resource_id=f"project:{index}", issued_at=now - 10,
            expires_at=now + 120, nonce=f"{index + 100:064x}")
        ticket = SignedAuthorizationTicket(
            claims, "approval-key-v1",
            self.keys.sign("approval-key-v1", canonical_ticket_claims(claims)))
        binding = AuthorizationBinding(
            **{name: getattr(claims, name)
               for name in AuthorizationBinding.__dataclass_fields__})
        auth.register_issued_ticket(ticket)
        self.assertEqual(
            auth.prepare_dispatch(ticket, binding, self.keys).value,
            "NEW_PREPARED")
        digest = hashlib.sha256(json.dumps(
            {name: getattr(binding, name)
             for name in binding.__dataclass_fields__},
            sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if target_state in ("CLAIMED", "RUNNING", "COMPLETED"):
            self.assertTrue(
                auth.claim_dispatch_intent(claims.request_id, generation, digest))
        if target_state in ("RUNNING", "COMPLETED"):
            self.assertTrue(
                auth.start_dispatch_intent(claims.request_id, generation, digest))
        if target_state == "COMPLETED":
            self.assertTrue(auth.complete_dispatch_intent(
                claims.request_id, generation, digest))
        return ticket, claims.request_id

    def build_root(self, generation, *, handler=None):
        td = self.tmp.name
        auth = GuardianAuthorizationLedger(Path(td) / "authorization.sqlite3")
        guardian = GuardianLedger(Path(td) / "guardian.sqlite3")
        guard = _Guard()

        def acquire_guard():
            guard.bind()
            return guard

        class Generation:
            class record:
                owner_generation = generation
                owner_instance_id = "b" * 32
                guardian_instance_id = ("a" * 32 if generation == 7
                                        else f"{generation:032x}")

        owner_fence = GuardianOwnerThreadFence(
            acquire_guard=acquire_guard,
            acquire_generation=lambda owner_guard: Generation(),
            mark_release_intent=lambda result: None,
            dispatch_handlers={"read_project": handler or (lambda p: p)},
            claim_dispatch_intent=auth.claim_dispatch_intent,
            start_dispatch_intent=auth.start_dispatch_intent,
            complete_dispatch_intent=auth.complete_dispatch_intent,
            command_timeout=1.0, shutdown_timeout=1.0)
        listener = Listener()
        root = GuardianCompositionRoot(
            owner_fence=owner_fence, authorization_ledger=auth,
            guardian_ledger=guardian,
            dispatch_supervisor=DispatchRecoverySupervisor(auth),
            resource_supervisor=ResourceRecoverySupervisor(
                guardian, EmptyOSAdapter()),
            listener=listener, key_provider=self.keys,
            proof_provider=FakeRecoveryFenceProofProvider(),
            session_authority=GuardianSessionAuthority(
                guardian_identity=PeerIdentity(
                    "S-1-5-80-9-8-7-6-5", 5252, 987654321),
                guardian_instance_id=Generation.record.guardian_instance_id,
                owner_generation=generation))
        self._roots.append((root, auth, guardian))
        return root, auth, listener

    def test_restart_prepared_claimed_completed_reaches_ready_no_replay(self):
        # Crash left PREPARED + CLAIMED + COMPLETED. Handler provably never
        # ran for the first two (handler starts only after RUNNING CAS), so
        # restart classifies FAILED_NO_EFFECT and may accept new work; the
        # consumed tickets can never re-execute.
        seed_auth = GuardianAuthorizationLedger(
            Path(self.tmp.name) / "authorization.sqlite3")
        tickets = {}
        for index, state in enumerate(("PREPARED", "CLAIMED", "COMPLETED")):
            ticket, request_id = self.seed_intent(seed_auth, index, state)
            tickets[state] = (ticket, request_id)
        seed_auth.close()

        executed = []
        root, auth, listener = self.build_root(
            8, handler=lambda p: executed.append(p) or p)
        report = root.start()
        self.assertTrue(report.accepting_requests)
        self.assertEqual(root.readiness, CompositionReadiness.READY)
        states = {state: auth.get_dispatch_intent(rid)[11]
                  for state, (_, rid) in tickets.items()}
        self.assertEqual(states, {"PREPARED": "FAILED_NO_EFFECT",
                                  "CLAIMED": "FAILED_NO_EFFECT",
                                  "COMPLETED": "COMPLETED"})
        self.assertEqual(executed, [])  # reconciliation never replays

    def test_restart_running_quarantines_and_blocks_until_audited(self):
        seed_auth = GuardianAuthorizationLedger(
            Path(self.tmp.name) / "authorization.sqlite3")
        _, running_id = self.seed_intent(seed_auth, 0, "RUNNING")
        seed_auth.close()

        # First restart: RUNNING -> UNKNOWN_QUARANTINED, RECOVERY_ONLY,
        # listener never starts, retry never replays.
        root, auth, listener = self.build_root(8)
        report = root.start()
        self.assertEqual(report.state,
                         GuardianServiceHostState.RECOVERY_ONLY)
        self.assertEqual(listener.started, [])
        self.assertEqual(auth.get_dispatch_intent(running_id)[11],
                         "UNKNOWN_QUARANTINED")
        self.assertEqual(root.retry_recovery().state,
                         GuardianServiceHostState.RECOVERY_ONLY)
        root.stop()
        auth.close()

        # Second restart without audit: still blocked (P0-G). Classifying
        # nothing new does not prove the earlier effect never happened.
        root2, auth2, listener2 = self.build_root(9)
        report2 = root2.start()
        self.assertEqual(report2.state,
                         GuardianServiceHostState.RECOVERY_ONLY)
        self.assertEqual(listener2.started, [])
        self.assertFalse(report2.accepting_requests)

        # Audited resolution unblocks a fresh composition; intent state
        # stays UNKNOWN_QUARANTINED forever and never replays.
        self.assertTrue(root2.resolve_unknown_dispatch_after_audit(
            running_id, audit_record_id="audit-unknown-1",
            evidence_sha256="e" * 64))
        self.assertFalse(root2.resolve_unknown_dispatch_after_audit(
            running_id, audit_record_id="audit-unknown-1",
            evidence_sha256="e" * 64))  # already resolved
        root2.stop()
        auth2.close()

        executed = []
        root3, auth3, listener3 = self.build_root(
            10, handler=lambda p: executed.append(p) or p)
        report3 = root3.start()
        self.assertTrue(report3.accepting_requests)
        self.assertEqual(auth3.get_dispatch_intent(running_id)[11],
                         "UNKNOWN_QUARANTINED")
        self.assertEqual(executed, [])
        events = [e[1] for e in auth3.dispatch_events(running_id)]
        self.assertIn("UNKNOWN_AUDIT_RESOLVED", events)

    def test_resolve_unknown_rejects_non_unknown_and_missing_audit(self):
        seed_auth = GuardianAuthorizationLedger(
            Path(self.tmp.name) / "authorization.sqlite3")
        _, prepared_id = self.seed_intent(seed_auth, 0, "PREPARED")
        self.assertFalse(seed_auth.resolve_unknown_dispatch_intent_after_audit(
            prepared_id, audit_record_id="a", evidence_sha256="e" * 64))
        with self.assertRaises(AuthorizationError):
            seed_auth.resolve_unknown_dispatch_intent_after_audit(
                prepared_id, audit_record_id="  ", evidence_sha256="e" * 64)
        with self.assertRaises(AuthorizationError):
            seed_auth.resolve_unknown_dispatch_intent_after_audit(
                prepared_id, audit_record_id="a", evidence_sha256="nope")
        seed_auth.close()

    def test_reconcile_batch_is_atomic_on_mixed_generations(self):
        # One intent from the recovery generation itself poisons the batch:
        # nothing is classified, durable state unchanged.
        seed_auth = GuardianAuthorizationLedger(
            Path(self.tmp.name) / "authorization.sqlite3")
        _, old_id = self.seed_intent(seed_auth, 0, "RUNNING", generation=7)
        _, new_id = self.seed_intent(seed_auth, 1, "PREPARED", generation=8,
                                     instance="8" * 32)
        supervisor = DispatchRecoverySupervisor(seed_auth)
        with self.assertRaises(AuthorizationError):
            supervisor.reconcile_after_restart(
                RecoveryFenceProof("9" * 32, 8, "f" * 64))
        self.assertEqual(seed_auth.get_dispatch_intent(old_id)[11], "RUNNING")
        self.assertEqual(seed_auth.get_dispatch_intent(new_id)[11], "PREPARED")
        self.assertEqual(supervisor.state,
                         RecoverySupervisorState.RECOVERY_ONLY)
        seed_auth.close()

    def test_terminal_intent_states_are_immutable(self):
        seed_auth = GuardianAuthorizationLedger(
            Path(self.tmp.name) / "authorization.sqlite3")
        _, completed_id = self.seed_intent(seed_auth, 0, "COMPLETED")
        # CAS entry points refuse terminal intents in every direction.
        digest = seed_auth.get_dispatch_intent(completed_id)[4]
        self.assertFalse(seed_auth.claim_dispatch_intent(
            completed_id, 7, digest))
        self.assertFalse(seed_auth.start_dispatch_intent(
            completed_id, 7, digest))
        self.assertFalse(seed_auth.complete_dispatch_intent(
            completed_id, 7, digest))
        self.assertEqual(seed_auth.get_dispatch_intent(completed_id)[11],
                         "COMPLETED")
        seed_auth.close()

    def test_dispatch_commit_uncertain_fences_whole_composition(self):
        root, auth, listener = self.build_root(7)
        self.assertTrue(root.start().accepting_requests)
        # Seed a fresh ticket without preparing it, then lose the commit ack.
        now = int(time.time())
        payload = b"payload-uncertain"
        claims = AuthorizationTicketClaims(
            ticket_id="6" * 32, request_id="7" * 32,
            issuer_id="approval-authority", audience="XGPlatformGuardian",
            gateway_sid=SID, gateway_pid=4242, gateway_creation_filetime=123456789,
            guardian_sid="S-1-5-80-9-8-7-6-5", guardian_pid=5252,
            guardian_creation_filetime=987654321,
            guardian_instance_id="a" * 32, owner_generation=7,
            session_id="3" * 32, connection_binding_id="4" * 32,
            operation="CREATE_REQUEST", handler_id="read_project",
            capability="project.read",
            payload_sha256=hashlib.sha256(payload).hexdigest(),
            policy_fingerprint="b" * 64, resource_type="project",
            resource_id="project:uncertain", issued_at=now - 10,
            expires_at=now + 120, nonce="d" * 64)
        ticket = SignedAuthorizationTicket(
            claims, "approval-key-v1",
            self.keys.sign("approval-key-v1", canonical_ticket_claims(claims)))
        auth.register_issued_ticket(ticket)
        peer = root._session_authority.open_offline_connection(
            peer_identity=PeerIdentity(SID, 4242, 123456789),
            connection_binding_id="4" * 32)
        session = root._session_authority.establish_offline_session(
            peer, session_id="3" * 32)

        def commit_then_lose_ack(db):
            db.execute("COMMIT")
            raise OSError("ack lost")

        with patch.object(GuardianAuthorizationLedger, "_commit",
                          side_effect=commit_then_lose_ack):
            submission = root.dispatch(ticket, session, payload)
        self.assertEqual(submission.result.value, "COMMIT_UNCERTAIN")
        self.assertIsNone(submission.future)
        # P0-G: not just the dispatcher — the whole composition fences,
        # listener stops, host no longer claims to accept.
        self.assertEqual(root.state, GuardianServiceHostState.FENCED)
        self.assertEqual(root.readiness, CompositionReadiness.FENCED)
        self.assertFalse(root.report().accepting_requests)
        self.assertEqual(listener.stopped, 1)
        with self.assertRaises(GuardianCompositionError):
            root.dispatch(ticket, session, payload)


if __name__ == "__main__":
    unittest.main()
