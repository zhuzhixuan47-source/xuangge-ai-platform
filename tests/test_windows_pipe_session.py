import queue
import threading
import unittest

from xg_platform.windows_named_pipe import HandshakeRegistry, NamedPipeError, PipeChannel
from xg_platform.windows_pipe_session import gateway_worker_handshake, worker_gateway_handshake

SERVICE_SID = "S-1-5-80-111-222-333-444-555"

class DuplexEndpoint:
    def __init__(self, incoming, outgoing):
        self.incoming=incoming; self.outgoing=outgoing; self.pending=bytearray()
    def read_some(self, handle, maximum, timeout_seconds, cancel_event):
        if cancel_event.is_set(): return b""
        if not self.pending:
            try: data=self.incoming.get(timeout=timeout_seconds)
            except queue.Empty: raise NamedPipeError("fake transport timeout")
            if data is None: return b""
            self.pending.extend(data)
        result=bytes(self.pending[:maximum]); del self.pending[:maximum]
        return result
    def write_some(self, handle, data, timeout_seconds, cancel_event):
        raw=bytes(data); self.outgoing.put(raw); return len(raw)

class PipeApi:
    def get_client_pid(self, handle): return 5252
    def get_server_pid(self, handle): return 4242
class IdentityApi:
    def process_has_sid(self, pid, sid): return pid==4242 and sid==SERVICE_SID

class PipeSessionHandshakeTests(unittest.TestCase):
    def _channels(self):
        a_to_b=queue.Queue(); b_to_a=queue.Queue()
        worker=PipeChannel(101,DuplexEndpoint(b_to_a,a_to_b))
        gateway=PipeChannel(101,DuplexEndpoint(a_to_b,b_to_a))
        return worker,gateway

    def test_bidirectional_pid_sid_and_one_time_challenge_handshake(self):
        worker,gateway=self._channels(); registry=HandshakeRegistry(); results=[]; errors=[]
        def server():
            try: results.append(gateway_worker_handshake(pipe_handle=202,expected_worker_pid=5252,
                gateway_pid=4242,service_sid=SERVICE_SID,pipe_api=PipeApi(),identity_api=IdentityApi(),
                registry=registry,channel=gateway,timeout_seconds=2))
            except Exception as exc: errors.append(exc)
        thread=threading.Thread(target=server); thread.start()
        request_id=worker_gateway_handshake(pipe_handle=303,worker_pid=5252,expected_gateway_pid=4242,
            service_sid=SERVICE_SID,pipe_api=PipeApi(),identity_api=IdentityApi(),channel=worker,timeout_seconds=2)
        thread.join(2)
        self.assertFalse(thread.is_alive()); self.assertEqual(errors,[])
        self.assertEqual(results,[request_id])

    def test_wrong_worker_pid_rejected(self):
        worker,gateway=self._channels(); registry=HandshakeRegistry(); errors=[]
        def server():
            try: gateway_worker_handshake(pipe_handle=202,expected_worker_pid=9999,gateway_pid=4242,
                service_sid=SERVICE_SID,pipe_api=PipeApi(),identity_api=IdentityApi(),registry=registry,
                channel=gateway,timeout_seconds=1)
            except Exception as exc: errors.append(exc)
        thread=threading.Thread(target=server); thread.start()
        with self.assertRaises(NamedPipeError):
            worker_gateway_handshake(pipe_handle=303,worker_pid=5252,expected_gateway_pid=4242,
                service_sid=SERVICE_SID,pipe_api=PipeApi(),identity_api=IdentityApi(),channel=worker,timeout_seconds=1)
        thread.join(2); self.assertTrue(errors)

    def test_gateway_service_sid_is_mandatory(self):
        worker,gateway=self._channels()
        class WrongIdentity:
            def process_has_sid(self,pid,sid): return False
        with self.assertRaises(NamedPipeError):
            worker_gateway_handshake(pipe_handle=303,worker_pid=5252,expected_gateway_pid=4242,
                service_sid=SERVICE_SID,pipe_api=PipeApi(),identity_api=WrongIdentity(),channel=worker,timeout_seconds=1)

    def test_challenge_schema_rejects_unexpected_fields(self):
        from xg_platform.windows_pipe_session import _validate_challenge
        for message in ({"request_id":"a"*32,"challenge":"b"*64,"status":"challenge","extra":1},
                        {"request_id":"a"*32,"challenge":"b"*64,"status":"accepted"}):
            with self.subTest(message=message), self.assertRaises(NamedPipeError): _validate_challenge(message)

if __name__ == "__main__": unittest.main()
