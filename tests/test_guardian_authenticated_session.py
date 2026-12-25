import threading
import unittest

from xg_platform.guardian_authorization import (
    AuthorizationTicketClaims, SignedAuthorizationTicket, canonical_ticket_claims,
    KeyStatus,
)
from xg_platform.guardian_authenticated_session import (
    AuthenticatedPeerContext, EstablishedSessionContext, GuardianSessionAuthority,
    GuardianSessionError, PeerIdentity,
)


class _Keys:
    def key_status(self, key_id): return KeyStatus.ACTIVE
    def sign(self, key_id, canonical): return b"sig:" + canonical[:12]
    def verify(self, key_id, canonical, signature):
        return signature == b"sig:" + canonical[:12]


class GuardianAuthenticatedSessionTests(unittest.TestCase):
    def setUp(self):
        self.gateway = PeerIdentity("S-1-5-80-1-2-3-4-5", 4242, 123456789)
        self.guardian = PeerIdentity("S-1-5-80-9-8-7-6-5", 5252, 987654321)
        self.instance = "d" * 32
        self.generation = 7
        self.session_id = "3" * 32
        self.connection_id = "4" * 32
        self.payload = b'{"action":"read"}'
        self.authority = GuardianSessionAuthority(
            guardian_identity=self.guardian,
            guardian_instance_id=self.instance,
            owner_generation=self.generation,
        )
        self.peer = self.authority.open_offline_connection(
            peer_identity=self.gateway, connection_binding_id=self.connection_id,
        )
        self.session = self.authority.establish_offline_session(
            self.peer, session_id=self.session_id,
        )
        self.keys = _Keys()
        claims = AuthorizationTicketClaims(
            ticket_id="1" * 32, request_id="2" * 32, issuer_id="approval-authority",
            audience="XGPlatformGuardian", gateway_sid=self.gateway.sid,
            gateway_pid=self.gateway.pid, gateway_creation_filetime=self.gateway.creation_filetime,
            guardian_sid=self.guardian.sid, guardian_pid=self.guardian.pid,
            guardian_creation_filetime=self.guardian.creation_filetime,
            guardian_instance_id=self.instance, owner_generation=self.generation,
            session_id=self.session_id, connection_binding_id=self.connection_id,
            operation="CREATE_REQUEST", handler_id="read_project", capability="project.read",
            payload_sha256=__import__("hashlib").sha256(self.payload).hexdigest(),
            policy_fingerprint="b" * 64, resource_type="project", resource_id="project:alpha",
            issued_at=1000, expires_at=1120, nonce="c" * 64,
        )
        self.ticket = SignedAuthorizationTicket(
            claims, "approval-key-v1",
            self.keys.sign("approval-key-v1", canonical_ticket_claims(claims)),
        )

    def test_valid_session_derives_binding_from_signed_claims(self):
        with self.authority.dispatch_binding(self.session, self.ticket) as binding:
            self.assertEqual(binding.gateway_pid, self.gateway.pid)
            self.assertEqual(binding.session_id, self.session_id)
            self.assertEqual(binding.connection_binding_id, self.connection_id)

    def test_caller_cannot_construct_peer_context_without_authority_seal(self):
        with self.assertRaises(GuardianSessionError):
            AuthenticatedPeerContext(self.authority, object(), self.connection_id, self.gateway)

    def test_caller_cannot_construct_session_context_without_authority_seal(self):
        with self.assertRaises(GuardianSessionError):
            EstablishedSessionContext(self.authority, object(), self.peer, self.session_id)

    def test_wrong_gateway_peer_identity_fails_closed(self):
        authority = GuardianSessionAuthority(
            guardian_identity=self.guardian, guardian_instance_id=self.instance,
            owner_generation=self.generation,
        )
        peer = authority.open_offline_connection(
            peer_identity=PeerIdentity(self.gateway.sid, 9999, self.gateway.creation_filetime),
            connection_binding_id="5" * 32,
        )
        session = authority.establish_offline_session(peer, session_id=self.session_id)
        with self.assertRaises(GuardianSessionError):
            with authority.dispatch_binding(session, self.ticket):
                self.fail("untrusted peer reached dispatch")

    def test_stale_owner_generation_fails_closed(self):
        authority = GuardianSessionAuthority(
            guardian_identity=self.guardian, guardian_instance_id=self.instance,
            owner_generation=self.generation + 1,
        )
        peer = authority.open_offline_connection(
            peer_identity=self.gateway, connection_binding_id=self.connection_id,
        )
        session = authority.establish_offline_session(peer, session_id=self.session_id)
        with self.assertRaises(GuardianSessionError):
            with authority.dispatch_binding(session, self.ticket):
                self.fail("stale generation reached dispatch")

    def test_closed_connection_cannot_dispatch(self):
        self.authority.close_connection(self.peer)
        with self.assertRaises(GuardianSessionError):
            with self.authority.dispatch_binding(self.session, self.ticket):
                self.fail("closed session reached dispatch")

    def test_session_id_cannot_be_replayed_on_another_connection(self):
        second_peer = self.authority.open_offline_connection(
            peer_identity=self.gateway, connection_binding_id="5" * 32,
        )
        with self.assertRaises(GuardianSessionError):
            self.authority.establish_offline_session(second_peer, session_id=self.session_id)

    def test_context_fields_cannot_be_replaced(self):
        with self.assertRaises(GuardianSessionError):
            self.session._session_id = "9" * 32
        with self.assertRaises(GuardianSessionError):
            self.peer._peer = PeerIdentity(self.gateway.sid, 9999, self.gateway.creation_filetime)

    def test_connection_close_serializes_after_dispatch_admission(self):
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()

        def dispatch_window():
            with self.authority.dispatch_binding(self.session, self.ticket):
                entered.set()
                release.wait(2)

        def close():
            self.authority.close_connection(self.peer)
            closed.set()

        worker = threading.Thread(target=dispatch_window)
        worker.start()
        self.assertTrue(entered.wait(1))
        closer = threading.Thread(target=close)
        closer.start()
        self.assertFalse(closed.wait(0.05))
        release.set()
        worker.join(1)
        closer.join(1)
        self.assertTrue(closed.is_set())
        with self.assertRaises(GuardianSessionError):
            with self.authority.dispatch_binding(self.session, self.ticket):
                self.fail("closed session reached dispatch")


if __name__ == "__main__":
    unittest.main()
