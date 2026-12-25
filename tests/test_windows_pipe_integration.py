import unittest
from xg_platform.windows_named_pipe import HandshakeRegistry, NamedPipeError, PipeChannel, authenticate_worker_client, validate_gateway_response, validate_worker_request
from xg_platform.windows_pipe_transport import Win32OverlappedTransport

class FakeDuplexOverlappedApi:
    def __init__(self):
        self.stream=bytearray(); self.closed=[]; self.next_event=100
    def create_event(self):
        self.next_event+=1; return self.next_event
    def new_overlapped(self,event): return {"event":event}
    def start_read(self,handle,buffer,overlapped):
        if not self.stream: return False,109
        count=min(len(buffer),len(self.stream)); buffer[:count]=self.stream[:count]; del self.stream[:count]
        return True,count
    def start_write(self,handle,buffer,overlapped):
        self.stream.extend(buffer); return True,len(buffer)
    def wait_event(self,event,timeout_ms): raise AssertionError("unexpected wait")
    def get_result(self,handle,overlapped,wait): raise AssertionError("unexpected pending result")
    def cancel(self,handle,overlapped): raise AssertionError("unexpected cancel")
    def close_handle(self,handle): self.closed.append(handle); return True

class PipeTransportContractIntegrationTests(unittest.TestCase):
    def test_worker_gateway_handshake_round_trip_uses_overlapped_transport(self):
        api=FakeDuplexOverlappedApi(); transport=Win32OverlappedTransport(api)
        worker=PipeChannel(501,transport); gateway=PipeChannel(501,transport); worker_pid=5252
        registry=HandshakeRegistry(); challenge=registry.issue(worker_pid)
        request={"request_id":challenge.request_id,"challenge":challenge.challenge,"worker_pid":worker_pid,
                 "payload":{"handler_id":"synthetic.read_only","arguments":{}}}
        worker.send(request); received=gateway.receive()
        pipe_api=type("PipeApi",(),{"get_client_pid":lambda self,handle:worker_pid})()
        self.assertEqual(authenticate_worker_client(77,worker_pid,pipe_api),worker_pid)
        validate_worker_request(received,worker_pid)
        registry.consume(received["request_id"],received["challenge"],worker_pid)
        response={"request_id":challenge.request_id,"status":"accepted","result":{"ready":True}}
        gateway.send(response); returned=worker.receive()
        validate_gateway_response(returned,challenge.request_id)
        self.assertEqual(returned,response); self.assertEqual(len(api.closed),6)
        with self.assertRaises(NamedPipeError): registry.consume(challenge.request_id,challenge.challenge,worker_pid)

    def test_invalid_peer_request_is_rejected_after_frame_decode(self):
        api=FakeDuplexOverlappedApi(); transport=Win32OverlappedTransport(api)
        worker=PipeChannel(502,transport); gateway=PipeChannel(502,transport)
        worker.send({"request_id":"bad","unexpected":True})
        with self.assertRaises(NamedPipeError): validate_worker_request(gateway.receive(),5252)

if __name__=="__main__": unittest.main()
