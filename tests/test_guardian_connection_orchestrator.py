
import unittest

from xg_platform.guardian_authenticated_session import GuardianSessionAuthority, PeerIdentity
from xg_platform.guardian_connection_orchestrator import (
    GuardianConnectionError, GuardianOfflineConnectionOrchestrator,
)
from xg_platform.guardian_handshake_contract import (
    GuardianGatewayHandshake, HandshakeIdentity, HandshakeRole,
)
from xg_platform.guardian_impersonation_contract import PipeClientImpersonationGuard
from xg_platform.guardian_security_contract import TokenSidClaim

GS = "S-1-5-80-1-2-3-4-5"
KS = "S-1-5-80-5-4-3-2-1"
IMG = "a" * 64
BINDING = "b" * 32


class PeerApi:
    def __init__(self):
        self.connected = True
        self.generation = b"G" * 16
        self.closed = False
        self.handle = object()

    def is_pipe_connected(self, pipe): return self.connected
    def get_pipe_connection_generation(self, pipe): return self.generation
    def get_peer_pid(self, pipe, role): return 101
    def open_process(self, pid): return self.handle
    def get_process_id(self, handle): return 101
    def get_creation_filetime(self, handle): return 1001
    def get_token_sid_claims(self, handle): return (TokenSidClaim(KS, True),)
    def is_token_restricted(self, handle): return False
    def get_image_identity_sha256(self, handle): return IMG
    def is_process_alive(self, handle): return not self.closed
    def close_process(self, handle): self.closed = True


class ImpersonationApi:
    def __init__(self): self.reverted = 0
    def impersonate_named_pipe_client(self, pipe): return True
    def get_thread_token_sid_claims(self): return (TokenSidClaim(KS, True),)
    def is_thread_token_restricted(self): return False
    def revert_to_self(self): self.reverted += 1; return True


class Fence:
    def fence_current_thread(self, reason): return True


class ProcessFence:
    def fence_guardian_process(self, reason): return True


class Crypto:
    def __init__(self): self.issued = set()
    def create_proof(self, transcript, role, stage):
        self.issued.add((transcript, role, stage))
        return (role.value + ":" + stage.value).encode()
    def verify_proof(self, transcript, role, stage, proof):
        return ((transcript, role, stage) in self.issued
                and proof == (role.value + ":" + stage.value).encode())


class Replay:
    def __init__(self): self.seen = set()
    def consume_once(self, *args):
        if args in self.seen: return False
        self.seen.add(args)
        return True


def identities():
    guardian = HandshakeIdentity(HandshakeRole.GUARDIAN, GS, 202, 2002, "2" * 32)
    gateway = HandshakeIdentity(HandshakeRole.GATEWAY, KS, 101, 1001, "1" * 32)
    return guardian, gateway


def build():
    guardian, gateway = identities()
    peer_api = PeerApi()
    imp_api = ImpersonationApi()
    crypto = Crypto()
    replay = Replay()
    authority = GuardianSessionAuthority(
        guardian_identity=PeerIdentity(GS, 202, 2002),
        guardian_instance_id=guardian.service_instance_id, owner_generation=7,
    )
    orchestrator = GuardianOfflineConnectionOrchestrator(
        guardian_identity=guardian, expected_gateway_sid=KS,
        expected_gateway_image_sha256=IMG, authority=authority,
        peer_api=peer_api,
        impersonation_guard=PipeClientImpersonationGuard(Fence(), ProcessFence()),
        impersonation_api=imp_api, crypto=crypto, replay_registry=replay,
    )
    connection = orchestrator.begin_offline_connection(
        pipe_handle=55, guardian_connection_binding_id=BINDING,
    )
    gateway_handshake = GuardianGatewayHandshake(
        gateway, guardian, BINDING, ((1, 0),), (1, 0), crypto,
    )
    return connection, gateway_handshake, peer_api, imp_api


class GuardianConnectionOrchestratorTests(unittest.TestCase):
    def test_os_peer_impersonation_mutual_handshake_then_session(self):
        connection, gateway, peer_api, imp_api = build()
        client_hello = gateway.begin_gateway()
        server_hello = connection.server_hello(client_hello)
        gateway.accept_guardian_hello(server_hello)
        client_proof = gateway.make_client_proof()
        server_proof = connection.verify_gateway_proof_and_make_server_proof(client_proof)
        gateway.verify_server_proof(server_proof)
        finished = gateway.make_client_finished()
        result = connection.verify_gateway_finished_and_establish(finished)
        self.assertIsNotNone(result.session)
        self.assertEqual(connection.state.value, "ESTABLISHED")
        self.assertEqual(imp_api.reverted, 1)
        self.assertFalse(peer_api.closed)
        connection.close()
        self.assertEqual(connection.state.value, "CLOSED")
        self.assertTrue(peer_api.closed)

    def test_hello_identity_must_match_os_captured_peer(self):
        connection, gateway, peer_api, _ = build()
        hello = gateway.begin_gateway()
        from dataclasses import replace
        wrong = replace(hello, identity=replace(hello.identity, process_id=999))
        with self.assertRaises(GuardianConnectionError):
            connection.server_hello(wrong)
        self.assertTrue(peer_api.closed)
        self.assertEqual(connection.state.value, "CLOSED")

    def test_disconnect_before_handshake_fails_closed(self):
        connection, gateway, peer_api, _ = build()
        peer_api.connected = False
        with self.assertRaises(GuardianConnectionError):
            connection.server_hello(gateway.begin_gateway())
        self.assertTrue(peer_api.closed)

    def test_client_controlled_connection_binding_cannot_replace_guardian_binding(self):
        connection, gateway, peer_api, _ = build()
        from dataclasses import replace
        hello = replace(gateway.begin_gateway(), connection_binding_id="c" * 32)
        with self.assertRaises(GuardianConnectionError):
            connection.server_hello(hello)
        self.assertTrue(peer_api.closed)


    def test_connection_handshake_is_pinned_to_original_ipc_thread(self):
        connection, gateway, peer_api, _ = build()
        hello = gateway.begin_gateway()
        errors = []
        worker = __import__("threading").Thread(
            target=lambda: self._capture_error(errors, connection.server_hello, hello)
        )
        worker.start()
        worker.join(1)
        self.assertEqual(len(errors), 1)
        self.assertRegex(str(errors[0]), "dedicated IPC thread")
        self.assertFalse(peer_api.closed)
        connection.close()
        self.assertTrue(peer_api.closed)

    @staticmethod
    def _capture_error(errors, fn, *args):
        try:
            fn(*args)
        except BaseException as exc:
            errors.append(exc)


if __name__ == "__main__":
    unittest.main()
