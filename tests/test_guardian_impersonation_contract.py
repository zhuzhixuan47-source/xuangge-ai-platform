import threading
import unittest
from xg_platform.guardian_security_contract import (
    TokenSidClaim, GuardianSecurityError, PipePeerRole, PeerProcessIdentity, BoundPeerProcess, validate_live_service_token,
)
from xg_platform.guardian_impersonation_contract import (
    PipeClientImpersonationGuard, ImpersonationError, ImpersonationFatalError, AuthenticatedPipePeer,
)
SID="S-1-5-80-1-2-3-4-5"
IMG="a"*64
class FakeFence:
    def __init__(self, result=True): self.reasons=[]; self.result=result
    def fence_current_thread(self, reason_code): self.reasons.append(reason_code); return self.result
class FakeProcessFence:
    def __init__(self, result=True): self.reasons=[]; self.result=result
    def fence_guardian_process(self, reason_code): self.reasons.append(reason_code); return self.result
class FakeApi:
    def __init__(self):
        self.calls=[]; self.impersonate=True; self.revert=True
        self.claims=(TokenSidClaim(SID,True),); self.raise_read=False
        self.restricted=False; self.raise_restricted=False
    def impersonate_named_pipe_client(self, pipe_handle):
        self.calls.append(("impersonate",pipe_handle)); return self.impersonate
    def get_thread_token_sid_claims(self):
        self.calls.append(("read_token",))
        if self.raise_read: raise OSError("fake token read failure")
        return self.claims
    def is_thread_token_restricted(self):
        self.calls.append(("is_restricted",))
        if self.raise_restricted: raise OSError("fake restricted query failure")
        return self.restricted
    def revert_to_self(self):
        self.calls.append(("revert",)); return self.revert

def make_guard(fence=None, process_fence=None):
    return PipeClientImpersonationGuard(fence or FakeFence(), process_fence or FakeProcessFence())
class FakePeerApi:
    def __init__(self):
        self.connected=True; self.generation=b"P"*16; self.alive=True
    def is_pipe_connected(self, pipe): return self.connected
    def get_pipe_connection_generation(self, pipe): return self.generation
    def is_process_alive(self, handle): return self.alive
    def close_process(self, handle): self.alive=False

def make_peer(pipe=55, role=PipePeerRole.GATEWAY_CLIENT, sid=SID, api=None):
    identity=PeerProcessIdentity(role,4455,123456,sid,IMG)
    api=api or FakePeerApi()
    return BoundPeerProcess(identity,pipe,api,object(),api.generation)

class ImpersonationContractTests(unittest.TestCase):
    def test_short_scope_reads_token_and_restricted_state_then_always_reverts(self):
        fence=FakeFence(); pf=FakeProcessFence(); api=FakeApi()
        self.assertEqual(make_guard(fence,pf).capture_client_claims(55,api),api.claims)
        self.assertEqual([x[0] for x in api.calls],["impersonate","read_token","is_restricted","revert"])
        self.assertEqual(fence.reasons,[]); self.assertEqual(pf.reasons,[])
    def test_impersonation_failure_still_attempts_revert(self):
        api=FakeApi(); api.impersonate=False
        with self.assertRaises(ImpersonationError): make_guard().capture_client_claims(55,api)
        self.assertEqual([x[0] for x in api.calls],["impersonate","revert"])
    def test_token_read_exception_still_reverts(self):
        api=FakeApi(); api.raise_read=True
        with self.assertRaises(ImpersonationError): make_guard().capture_client_claims(55,api)
        self.assertEqual([x[0] for x in api.calls],["impersonate","read_token","revert"])
    def test_restricted_query_exception_still_reverts(self):
        api=FakeApi(); api.raise_restricted=True
        with self.assertRaises(ImpersonationError): make_guard().capture_client_claims(55,api)
        self.assertEqual(api.calls[-1],("revert",))
    def test_restricted_impersonation_token_is_rejected_after_revert(self):
        api=FakeApi(); api.restricted=True
        with self.assertRaises(ImpersonationError): make_guard().capture_client_claims(55,api)
        self.assertEqual(api.calls[-1],("revert",))
    def test_impersonation_failure_still_reverts_on_baseexception(self):
        class FatalRead(FakeApi):
            def get_thread_token_sid_claims(self): self.calls.append(("read_token",)); raise KeyboardInterrupt()
        api=FatalRead()
        with self.assertRaises(KeyboardInterrupt): make_guard().capture_client_claims(55,api)
        self.assertEqual(api.calls[-1],("revert",))
    def test_revert_failure_permanently_fences_process_and_ipc_thread(self):
        fence=FakeFence(); pf=FakeProcessFence(); api=FakeApi(); api.revert=False
        guard=make_guard(fence,pf)
        with self.assertRaises(ImpersonationFatalError): guard.capture_client_claims(55,api)
        self.assertEqual(pf.reasons,["IMPERSONATION_REVERT_FAILED"])
        self.assertEqual(fence.reasons,["IMPERSONATION_REVERT_FAILED"])
        api.revert=True
        with self.assertRaises(ImpersonationFatalError): guard.capture_client_claims(55,api)
        self.assertEqual(len(api.calls),4)
    def test_revert_exception_permanently_fences(self):
        class BrokenRevert(FakeApi):
            def revert_to_self(self): self.calls.append(("revert",)); raise OSError()
        fence=FakeFence(); pf=FakeProcessFence(); api=BrokenRevert()
        with self.assertRaises(ImpersonationFatalError): make_guard(fence,pf).capture_client_claims(55,api)
        self.assertEqual(pf.reasons,["IMPERSONATION_REVERT_FAILED"])
        self.assertEqual(fence.reasons,["IMPERSONATION_REVERT_FAILED"])
    def test_process_fence_failure_is_fatal_baseexception(self):
        api=FakeApi(); api.revert=False
        with self.assertRaisesRegex(ImpersonationFatalError,"not confirmed"):
            make_guard(FakeFence(),FakeProcessFence(False)).capture_client_claims(55,api)
    def test_thread_fence_failure_is_fatal(self):
        api=FakeApi(); api.revert=False
        with self.assertRaises(ImpersonationFatalError):
            make_guard(FakeFence(False),FakeProcessFence(True)).capture_client_claims(55,api)
    def test_wrong_service_sid_is_rejected_after_revert(self):
        api=FakeApi(); api.claims=(TokenSidClaim("S-1-5-80-9-8-7-6-5",True),)
        with self.assertRaises(GuardianSecurityError): validate_live_service_token(
            make_guard().capture_client_claims(55,api),SID)
        self.assertEqual(api.calls[-1],("revert",))
    def test_deny_only_sid_is_rejected_after_revert(self):
        api=FakeApi(); api.claims=(TokenSidClaim(SID,True,True),)
        with self.assertRaises(GuardianSecurityError): validate_live_service_token(
            make_guard().capture_client_claims(55,api),SID)
        self.assertEqual(api.calls[-1],("revert",))
    def test_invalid_pipe_handle_is_rejected_before_impersonation(self):
        api=FakeApi()
        with self.assertRaises(ImpersonationError): make_guard().capture_client_claims(0,api)
        self.assertEqual(api.calls,[])
    def test_cross_thread_use_is_rejected(self):
        guard=make_guard(); api=FakeApi(); results=[]
        def run():
            try: guard.capture_client_claims(55,api); results.append("unexpected")
            except ImpersonationError: results.append("rejected")
        thread=threading.Thread(target=run); thread.start(); thread.join(2)
        self.assertEqual(results,["rejected"]); self.assertEqual(api.calls,[])
    def test_guard_binding_cannot_be_replaced(self):
        with self.assertRaises(AttributeError): make_guard()._fenced=False
    def test_bound_gateway_peer_requires_same_pipe_handle_and_role(self):
        api=FakeApi(); guard=make_guard()
        with self.assertRaises(ImpersonationError): guard.authenticate_bound_gateway_peer(56,make_peer(),SID,api)
        with self.assertRaises(ImpersonationError): guard.authenticate_bound_gateway_peer(55,make_peer(role=PipePeerRole.GUARDIAN_SERVER),SID,api)
        self.assertEqual(api.calls,[])
    def test_bound_gateway_peer_requires_matching_process_sid_and_thread_token_sid(self):
        api=FakeApi()
        with self.assertRaises(ImpersonationError): make_guard().authenticate_bound_gateway_peer(55,make_peer(sid="S-1-5-80-9-8-7-6-5"),SID,api)
        api=FakeApi(); api.claims=(TokenSidClaim("S-1-5-80-9-8-7-6-5",True),)
        with self.assertRaises(GuardianSecurityError): make_guard().authenticate_bound_gateway_peer(55,make_peer(),SID,api)
    def test_closed_peer_binding_cannot_authenticate(self):
        api=FakeApi(); peer=make_peer(); peer.close()
        with self.assertRaises(ImpersonationError): make_guard().authenticate_bound_gateway_peer(55,peer,SID,api)
        self.assertEqual(api.calls,[])

    def test_reused_pipe_handle_generation_cannot_authenticate(self):
        api=FakeApi(); peer_api=FakePeerApi(); peer=make_peer(api=peer_api)
        peer_api.generation=b"Q"*16
        with self.assertRaises(ImpersonationError): make_guard().authenticate_bound_gateway_peer(55,peer,SID,api)
        self.assertEqual(api.calls,[])

    def test_pipe_disconnect_during_impersonation_invalidates_authentication(self):
        api=FakeApi(); peer_api=FakePeerApi(); peer=make_peer(api=peer_api)
        class DisconnectOnRevert(FakeApi):
            def revert_to_self(self):
                result=super().revert_to_self(); peer_api.connected=False; return result
        with self.assertRaises(ImpersonationError): make_guard().authenticate_bound_gateway_peer(55,peer,SID,DisconnectOnRevert())

    def test_bound_gateway_peer_returns_connection_bound_identity(self):
        api=FakeApi(); peer=make_peer()
        result=make_guard().authenticate_bound_gateway_peer(55,peer,SID,api)
        self.assertIsInstance(result,AuthenticatedPipePeer)
        self.assertEqual(result.pipe_handle,55); self.assertEqual(result.process_identity,peer.identity)
        self.assertEqual(result.connection_generation,peer.connection_generation)
        self.assertEqual(result.service_sid,SID); self.assertEqual(api.calls[-1],("revert",))
    def test_import_has_no_win32_side_effects(self):
        import xg_platform.guardian_impersonation_contract as module
        self.assertFalse(hasattr(module,"ImpersonateNamedPipeClient"))
        self.assertFalse(hasattr(module,"RevertToSelf"))
if __name__=="__main__": unittest.main()

