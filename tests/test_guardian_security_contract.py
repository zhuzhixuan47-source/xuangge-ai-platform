import unittest
from xg_platform.guardian_security_contract import *

GS="S-1-5-80-1-2-3-4-5"; KS="S-1-5-80-5-4-3-2-1"; IMG="a"*64
class Fake:
    def __init__(self):
        self.handle=object(); self.closed=[]; self.alive=[True,True]
        self.connected=True; self.generation=b"G"*16
        self.claims=(TokenSidClaim(GS,True),); self.image=IMG; self.creation=123456
    def is_pipe_connected(self,h): return self.connected
    def get_pipe_connection_generation(self,h): return self.generation
    def get_peer_pid(self,h,r): return 4455
    def open_process(self,p): self.opened=p; return self.handle
    def get_process_id(self,h): return 4455
    def get_creation_filetime(self,h): return self.creation
    def get_token_sid_claims(self,h): return self.claims
    def get_image_identity_sha256(self,h): return self.image
    def is_token_restricted(self,h): return False
    def is_process_alive(self,h): return self.alive.pop(0) if self.alive else True
    def close_process(self,h): self.closed.append(h)

class GuardianSecurityTests(unittest.TestCase):
    def test_pinned_service_specs_are_distinct(self):
        self.assertNotEqual(GUARDIAN_IDENTITY_SPEC.account_name,GATEWAY_IDENTITY_SPEC.account_name)
        with self.assertRaises(GuardianSecurityError): ServiceIdentitySpec(GUARDIAN_SERVICE_NAME,GATEWAY_SERVICE_ACCOUNT)
    def test_service_sid_must_be_enabled_unrestricted(self):
        with self.assertRaises(GuardianSecurityError): ServiceIdentitySpec(GUARDIAN_SERVICE_NAME,GUARDIAN_SERVICE_ACCOUNT,0)
    def test_guardian_pipe_is_fixed_versioned_endpoint(self):
        self.assertEqual(GUARDIAN_PIPE_NAME,r"\\.\pipe\XGPlatformGuardian.v1")
    def test_pipe_dacl_has_only_system_guardian_and_gateway(self):
        self.assertEqual(build_guardian_pipe_sddl(GS,KS),f"D:P(A;;GA;;;SY)(A;;GA;;;{GS})(A;;GRGW;;;{KS})")
    def test_pipe_dacl_rejects_sid_collision_and_invalid_sid(self):
        for args in ((GS,GS),("S-1-5-18",KS)):
            with self.assertRaises(GuardianSecurityError): build_guardian_pipe_sddl(*args)
    def test_token_requires_exact_enabled_non_deny_only_sid(self):
        validate_live_service_token((TokenSidClaim(GS,True),),GS)
        for claims in ((),(TokenSidClaim(KS,True),),(TokenSidClaim(GS,False),),(TokenSidClaim(GS,True,True),),(TokenSidClaim(GS,True,False,True),),(TokenSidClaim(GS,True),TokenSidClaim(GS,True))):
            with self.subTest(claims=claims),self.assertRaises(GuardianSecurityError): validate_live_service_token(claims,GS)
    def test_capture_binds_pipe_pid_creation_token_and_image_to_same_handle(self):
        api=Fake()
        with capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api) as bound:
            self.assertEqual(bound.identity,PeerProcessIdentity(PipePeerRole.GUARDIAN_SERVER,4455,123456,GS,IMG))
            self.assertIs(api.opened,4455)
        self.assertEqual(api.closed,[api.handle])
    def test_capture_rejects_pid_mismatch_and_closes_handle(self):
        class Bad(Fake):
            def get_process_id(self,h): return 999
        api=Bad()
        with self.assertRaises(GuardianSecurityError): capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        self.assertEqual(api.closed,[api.handle])
    def test_capture_rejects_pid_reuse_or_exit_during_capture(self):
        api=Fake(); api.alive=[True,False]
        with self.assertRaises(GuardianSecurityError): capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        self.assertEqual(api.closed,[api.handle])
    def test_capture_rejects_wrong_token_or_image(self):
        api=Fake(); api.claims=(TokenSidClaim(KS,True),)
        with self.assertRaises(GuardianSecurityError): capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        api=Fake(); api.image="b"*64
        with self.assertRaises(GuardianSecurityError): capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
    def test_capture_rejects_invalid_creation_time_and_adapter_error(self):
        api=Fake(); api.creation=0
        with self.assertRaises(GuardianSecurityError): capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        class Broken(Fake):
            def get_image_identity_sha256(self,h): raise OSError()
        api=Broken()
        with self.assertRaises(GuardianSecurityError): capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        self.assertEqual(api.closed,[api.handle])
    def test_peer_identity_change_is_rejected(self):
        a=PeerProcessIdentity(PipePeerRole.GUARDIAN_SERVER,44,100,GS,IMG)
        b=PeerProcessIdentity(PipePeerRole.GUARDIAN_SERVER,44,101,GS,IMG)
        with self.assertRaises(GuardianSecurityError): assert_peer_identity_matches(a,b)
    def test_restricted_token_is_rejected(self):
        class Restricted(Fake):
            def is_token_restricted(self,h): return True
        api=Restricted()
        with self.assertRaises(GuardianSecurityError): capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        self.assertEqual(api.closed,[api.handle])
    def test_bound_peer_fields_cannot_be_replaced(self):
        api=Fake(); bound=capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        with self.assertRaises(AttributeError): bound.identity=bound.identity
        bound.close()
    def test_connection_generation_and_live_state_are_checked(self):
        api=Fake(); bound=capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        self.assertTrue(bound.assert_live_for_pipe(88))
        api.generation=b"N"*16
        with self.assertRaises(GuardianSecurityError): bound.assert_live_for_pipe(88)
        api.generation=bound.connection_generation; api.connected=False
        with self.assertRaises(GuardianSecurityError): bound.assert_live_for_pipe(88)
        bound.close()

    def test_capture_rejects_pipe_disconnect_or_handle_reuse_during_capture(self):
        class Reused(Fake):
            def __init__(self): super().__init__(); self.generation_calls=0
            def get_pipe_connection_generation(self,h):
                self.generation_calls += 1
                return b"A"*16 if self.generation_calls == 1 else b"B"*16
        api=Reused()
        with self.assertRaises(GuardianSecurityError): capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        self.assertEqual(api.closed,[api.handle])

    def test_close_is_idempotent_and_closed_binding_cannot_reenter(self):
        api=Fake(); bound=capture_pipe_peer(88,PipePeerRole.GUARDIAN_SERVER,GS,IMG,api)
        bound.close(); bound.close()
        self.assertEqual(api.closed,[api.handle])
        with self.assertRaises(GuardianSecurityError): bound.__enter__()
    def test_import_has_no_win32_or_scm_side_effects(self):
        import xg_platform.guardian_security_contract as module
        self.assertFalse(hasattr(module,"CreateNamedPipeW"))
        self.assertFalse(hasattr(module,"StartServiceW"))

if __name__=="__main__": unittest.main()

