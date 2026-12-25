import unittest
import inspect
from unittest import mock
from xg_platform.windows_named_pipe import NamedPipeError
from xg_platform.windows_pipe_server_factory import (
    PipeServerFactory, PipeServerSecurityError, PipeServerSecurityPolicy, FILE_FLAG_FIRST_PIPE_INSTANCE,
    build_pipe_server_security_policy, PIPE_ACCESS_DUPLEX, FILE_FLAG_OVERLAPPED,
    PIPE_TYPE_BYTE, PIPE_READMODE_BYTE, PIPE_WAIT, PIPE_REJECT_REMOTE_CLIENTS)

SID="S-1-5-80-1799448623-2245321918-2586665950-187718447-2671723986"

class FakeServerApi:
    def __init__(self,verified=True,handle=123,disconnect_error=False,close_error=False):
        self.verified=verified;self.handle=handle;self.disconnect_error=disconnect_error;self.close_error=close_error
        self.created=[];self.verified_handles=[];self.disconnected=[];self.closed=[]
    def create_named_pipe(self,*args):self.created.append(args);return self.handle
    def verify_live_security(self,handle,policy):self.verified_handles.append((handle,policy));return self.verified
    def verify_process_service_identity(self,service_sid):self.identity_sid=service_sid;return True
    def disconnect(self,handle):
        self.disconnected.append(handle)
        if self.disconnect_error:raise OSError("disconnect failed")
    def close(self,handle):
        self.closed.append(handle)
        if self.close_error:raise OSError("close failed")

class PipeServerFactoryTests(unittest.TestCase):
    def test_native_production_entrypoint_has_no_api_injection_parameter(self):
        parameters=inspect.signature(PipeServerFactory.for_native_windows_service).parameters
        self.assertEqual(set(parameters),{"service_sid","buffer_size"})
        with mock.patch("xg_platform.windows_pipe_server_factory.os.name", "posix"):
            with self.assertRaisesRegex(PipeServerSecurityError,"requires Windows"):
                PipeServerFactory.for_native_windows_service(service_sid=SID)

    def test_policy_is_exact_protected_system_and_service_sid(self):
        policy=build_pipe_server_security_policy(SID)
        self.assertEqual(policy.service_sid,SID)
        self.assertEqual(policy.sddl,f"D:P(A;;GA;;;SY)(A;;GA;;;{SID})")
        with self.assertRaises(PipeServerSecurityError):PipeServerSecurityPolicy(SID,"D:(A;;GA;;;WD)")
    def test_create_uses_overlapped_byte_pipe_single_instance_and_rejects_remote(self):
        api=FakeServerApi();owner=PipeServerFactory(api=api,service_sid=SID).create("XGGuardianControl")
        name,open_mode,pipe_mode,instances,outbuf,inbuf,timeout,sddl=api.created[0]
        self.assertEqual(name,chr(92)*2+"."+chr(92)+"pipe"+chr(92)+"XGGuardianControl")
        self.assertEqual(open_mode,PIPE_ACCESS_DUPLEX|FILE_FLAG_OVERLAPPED|FILE_FLAG_FIRST_PIPE_INSTANCE)
        self.assertEqual(pipe_mode,PIPE_TYPE_BYTE|PIPE_READMODE_BYTE|PIPE_WAIT|PIPE_REJECT_REMOTE_CLIENTS)
        self.assertEqual(instances,1);self.assertEqual(outbuf,65536);self.assertEqual(inbuf,65536);self.assertEqual(timeout,0)
        self.assertEqual(sddl,build_pipe_server_security_policy(SID).sddl)
        self.assertEqual(owner.handle,123);self.assertEqual(api.verified_handles[0][0],123)
        self.assertEqual(api.identity_sid,SID)
        owner.close();self.assertEqual(api.disconnected,[123]);self.assertEqual(api.closed,[123])
    def test_invalid_pipe_name_rejected_before_native_creation(self):
        api=FakeServerApi();factory=PipeServerFactory(api=api,service_sid=SID)
        for name in ("", "../bad", "x\\y", r"\\server\pipe\bad", "a"*181):
            with self.assertRaises(PipeServerSecurityError):factory.create(name)
        self.assertEqual(api.created,[])
    def test_live_security_verification_false_closes_before_returning(self):
        api=FakeServerApi(verified=False);factory=PipeServerFactory(api=api,service_sid=SID)
        with self.assertRaisesRegex(PipeServerSecurityError,"handle closed"):factory.create("XGGuardianControl")
        self.assertEqual(api.disconnected,[123]);self.assertEqual(api.closed,[123])
    def test_live_security_verification_exception_fails_closed(self):
        class RaisingApi(FakeServerApi):
            def verify_live_security(self,handle,policy):raise OSError("query failed")
        api=RaisingApi();factory=PipeServerFactory(api=api,service_sid=SID)
        with self.assertRaisesRegex(PipeServerSecurityError,"handle closed"):factory.create("XGGuardianControl")
        self.assertEqual(api.closed,[123])
    def test_cleanup_failure_quarantines_handle_and_never_returns_owner(self):
        api=FakeServerApi(verified=False,disconnect_error=True);factory=PipeServerFactory(api=api,service_sid=SID)
        with self.assertRaisesRegex(PipeServerSecurityError,"quarantined"):factory.create("XGGuardianControl")
        self.assertEqual(api.disconnected,[123]);self.assertEqual(api.closed,[])
        self.assertEqual(len(factory._quarantine),1)
    def test_invalid_sid_and_buffer_size_rejected(self):
        api=FakeServerApi()
        with self.assertRaises(PipeServerSecurityError):PipeServerFactory(api=api,service_sid="S-1-5-18")
        for size in (True,4095,1048577,1.5):
            with self.assertRaises(PipeServerSecurityError):PipeServerFactory(api=api,service_sid=SID,buffer_size=size)

    def test_service_identity_failure_prevents_pipe_creation(self):
        class IdentityDeniedApi(FakeServerApi):
            def verify_process_service_identity(self,service_sid):return False
        api=IdentityDeniedApi();factory=PipeServerFactory(api=api,service_sid=SID)
        with self.assertRaisesRegex(PipeServerSecurityError,"Guardian Service SID"):
            factory.create("XGGuardianControl")
        self.assertEqual(api.created,[])
    def test_service_identity_exception_prevents_pipe_creation(self):
        class IdentityErrorApi(FakeServerApi):
            def verify_process_service_identity(self,service_sid):raise OSError("token query failed")
        api=IdentityErrorApi();factory=PipeServerFactory(api=api,service_sid=SID)
        with self.assertRaisesRegex(PipeServerSecurityError,"not verified"):
            factory.create("XGGuardianControl")
        self.assertEqual(api.created,[])

    def test_invalid_handle_from_backend_rejected(self):
        for handle in (0,-1,True,"123"):
            api=FakeServerApi(handle=handle)
            with self.assertRaises(PipeServerSecurityError):PipeServerFactory(api=api,service_sid=SID).create("XGGuardianControl")
            self.assertEqual(api.verified_handles,[])

if __name__=="__main__":unittest.main()
