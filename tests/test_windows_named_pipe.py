import unittest
import threading
import struct
import json
import time
from xg_platform.windows_named_pipe import (
    FILE_FLAG_FIRST_PIPE_INSTANCE,FILE_FLAG_OVERLAPPED,PIPE_ACCESS_DUPLEX,PIPE_REJECT_REMOTE_CLIENTS,client_pipe_flags,
    HandshakeRegistry,NamedPipeError,authenticate_gateway_server,authenticate_worker_client,
    build_session_pipe_name,server_pipe_mode,server_pipe_open_mode,validate_session_pipe_name,
    PipeChannel,validate_worker_request,validate_gateway_response,MAX_PIPE_FRAME_BYTES)
from xg_platform.windows_overlapped_pipe import (
    Win32OverlappedPipeTransport, WAIT_OBJECT_0, WAIT_TIMEOUT, WAIT_FAILED)
from xg_platform.windows_pipe_handle_owner import PipeHandleOwner, OwnedPipeTransport, PipeHandleState
SERVICE_SID="S-1-5-80-123456789-123456789-123456789-123456789-123456789"
class FakePipeApi:
    def __init__(self,client_pid=5252,server_pid=4242): self.client_pid=client_pid; self.server_pid=server_pid
    def get_client_pid(self,handle): return self.client_pid
    def get_server_pid(self,handle): return self.server_pid
class FakeIdentityApi:
    def __init__(self,members=True): self.members=members; self.checked=[]
    def process_has_sid(self,pid,sid): self.checked.append((pid,sid)); return self.members
class NamedPipePolicyTests(unittest.TestCase):
    def test_pipe_name_is_session_scoped_and_strict(self):
        name=build_session_pipe_name("a"*32); self.assertEqual(validate_session_pipe_name(name),name)
        bad=(r"\\.\pipe\Other."+("a"*32),r"\\.\pipe\XGPlatformGateway.short",r"\\.\pipe\XGPlatformGateway."+("A"*32),r"\\.\pipe\XGPlatformGateway."+("a"*32)+r"\extra")
        for value in bad:
            with self.subTest(value=value),self.assertRaises(NamedPipeError): validate_session_pipe_name(value)
    def test_server_flags_require_first_instance_duplex_and_remote_rejection(self):
        self.assertEqual(server_pipe_open_mode(),PIPE_ACCESS_DUPLEX|FILE_FLAG_FIRST_PIPE_INSTANCE|FILE_FLAG_OVERLAPPED)
        self.assertEqual(client_pipe_flags(),FILE_FLAG_OVERLAPPED)
        self.assertTrue(server_pipe_mode()&PIPE_REJECT_REMOTE_CLIENTS)
    def test_worker_client_pid_is_checked_against_created_worker(self):
        self.assertEqual(authenticate_worker_client(77,5252,FakePipeApi()),5252)
        with self.assertRaises(NamedPipeError): authenticate_worker_client(77,5253,FakePipeApi())
    def test_gateway_server_pid_and_service_sid_both_required(self):
        identity=FakeIdentityApi()
        self.assertEqual(authenticate_gateway_server(88,4242,SERVICE_SID,FakePipeApi(),identity),4242)
        self.assertEqual(identity.checked,[(4242,SERVICE_SID)])
    def test_wrong_gateway_server_pid_rejected_before_token_check(self):
        identity=FakeIdentityApi()
        with self.assertRaises(NamedPipeError): authenticate_gateway_server(88,9999,SERVICE_SID,FakePipeApi(),identity)
        self.assertEqual(identity.checked,[])
    def test_gateway_without_service_sid_rejected(self):
        with self.assertRaises(NamedPipeError): authenticate_gateway_server(88,4242,SERVICE_SID,FakePipeApi(),FakeIdentityApi(False))
    def test_pipe_pid_query_failure_fails_closed(self):
        class Broken:
            def get_client_pid(self,h): raise OSError("query failed")
            def get_server_pid(self,h): raise OSError("query failed")
        with self.assertRaises(NamedPipeError): authenticate_worker_client(77,5252,Broken())
        with self.assertRaises(NamedPipeError): authenticate_gateway_server(88,4242,SERVICE_SID,Broken(),FakeIdentityApi())
    def test_handshake_challenge_is_bound_to_pid_and_single_use(self):
        reg=HandshakeRegistry(); c=reg.issue(5252); reg.consume(c.request_id,c.challenge,5252)
        with self.assertRaises(NamedPipeError): reg.consume(c.request_id,c.challenge,5252)
    def test_wrong_pid_consumes_and_rejects_challenge(self):
        reg=HandshakeRegistry(); c=reg.issue(5252)
        with self.assertRaises(NamedPipeError): reg.consume(c.request_id,c.challenge,5253)
        with self.assertRaises(NamedPipeError): reg.consume(c.request_id,c.challenge,5252)
    def test_wrong_challenge_consumes_and_rejects(self):
        reg=HandshakeRegistry(); c=reg.issue(5252)
        with self.assertRaises(NamedPipeError): reg.consume(c.request_id,"0"*64,5252)
        with self.assertRaises(NamedPipeError): reg.consume(c.request_id,c.challenge,5252)
    def test_expiry_fails_closed(self):
        now=[100.0]; reg=HandshakeRegistry(ttl_seconds=2,clock=lambda:now[0]); c=reg.issue(5252); now[0]=103.0
        with self.assertRaises(NamedPipeError): reg.consume(c.request_id,c.challenge,5252)
    def test_invalid_ttl_and_pid_rejected(self):
        for ttl in (0,31,True,"2"):
            with self.subTest(ttl=ttl),self.assertRaises(NamedPipeError): HandshakeRegistry(ttl_seconds=ttl)
        with self.assertRaises(NamedPipeError): HandshakeRegistry().issue(0)
    def test_concurrent_replay_can_consume_challenge_only_once(self):
        registry=HandshakeRegistry(); challenge=registry.issue(5252); barrier=threading.Barrier(12); results=[]; lock=threading.Lock()
        def attempt():
            barrier.wait()
            try:
                registry.consume(challenge.request_id,challenge.challenge,5252); result=True
            except NamedPipeError:
                result=False
            with lock: results.append(result)
        threads=[threading.Thread(target=attempt) for _ in range(12)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=2)
        self.assertEqual(sum(results),1)
        self.assertEqual(len(results),12)

    def test_expired_challenges_are_pruned_on_issue(self):
        now=[10.0]; registry=HandshakeRegistry(ttl_seconds=1,clock=lambda:now[0])
        old=registry.issue(5252); now[0]=12.0; fresh=registry.issue(5253)
        self.assertEqual(len(registry._pending),1)
        self.assertIn(fresh.request_id,registry._pending)
        with self.assertRaises(NamedPipeError): registry.consume(old.request_id,old.challenge,5252)

    def test_unknown_request_id_rejected(self):
        with self.assertRaises(NamedPipeError): HandshakeRegistry().consume("f"*32,"e"*64,5252)

    def test_consume_requires_exact_positive_integer_worker_pid(self):
        registry=HandshakeRegistry(); challenge=registry.issue(1)
        for invalid in (True,1.0,"1",0,-1):
            with self.subTest(worker_pid=invalid),self.assertRaises(NamedPipeError):
                registry.consume(challenge.request_id,challenge.challenge,invalid)
        # Type-invalid calls do not consume the valid challenge.
        registry.consume(challenge.request_id,challenge.challenge,1)

    def test_pending_challenge_capacity_is_bounded(self):
        registry=HandshakeRegistry(max_pending=2)
        registry.issue(5252); registry.issue(5253)
        with self.assertRaisesRegex(NamedPipeError,"capacity is exhausted"):
            registry.issue(5254)
        with self.assertRaises(NamedPipeError): HandshakeRegistry(max_pending=0)

    def test_worker_pid_requires_exact_integer(self):
        base={"request_id":"a"*32,"challenge":"b"*64,"worker_pid":5252,"payload":{}}
        for value in (5252.0,True,"5252"):
            message=dict(base,worker_pid=value)
            with self.subTest(value=value),self.assertRaises(NamedPipeError):
                validate_worker_request(message,5252)
        with self.assertRaises(NamedPipeError): validate_worker_request(base,5252.0)

class FakeTransport:
    def __init__(self, incoming=b"", read_chunk=3, write_chunk=2, clock=None):
        self.incoming=bytearray(incoming); self.read_chunk=read_chunk; self.write_chunk=write_chunk; self.written=bytearray()
    def read_some(self, handle, maximum, timeout_seconds, cancel_event):
        if cancel_event.is_set(): return b""
        if not self.incoming: return b""
        count=min(maximum,self.read_chunk,len(self.incoming)); result=bytes(self.incoming[:count]); del self.incoming[:count]; return result
    def write_some(self, handle, data, timeout_seconds, cancel_event):
        if cancel_event.is_set(): return 0
        count=min(len(data),self.write_chunk); self.written.extend(data[:count]); return count

class PipeChannelTests(unittest.TestCase):
    def _frame(self, raw): return struct.pack("!I",len(raw))+raw
    def test_partial_reads_and_writes_round_trip(self):
        message={"request_id":"a"*32,"status":"accepted","result":{"ok":True}}
        raw=json.dumps(message,separators=(",",":")).encode()
        transport=FakeTransport(self._frame(raw),read_chunk=2,write_chunk=1)
        channel=PipeChannel(123,transport)
        self.assertEqual(channel.receive(),message)
        channel.send(message)
        self.assertEqual(bytes(transport.written),self._frame(raw))
    def test_zero_and_oversized_frames_rejected(self):
        for size in (0,MAX_PIPE_FRAME_BYTES+1):
            channel=PipeChannel(123,FakeTransport(struct.pack("!I",size)))
            with self.assertRaises(NamedPipeError): channel.receive()
    def test_duplicate_json_keys_and_invalid_utf8_rejected(self):
        for raw in (b'{"x":1,"x":2}',b'\xff'):
            with self.subTest(raw=raw),self.assertRaises(NamedPipeError): PipeChannel(123,FakeTransport(self._frame(raw))).receive()
    def test_non_object_json_rejected(self):
        with self.assertRaises(NamedPipeError): PipeChannel(123,FakeTransport(self._frame(b'[1,2]'))).receive()
    def test_eof_mid_header_and_mid_body_rejected(self):
        for raw in (b'\x00\x00',struct.pack('!I',5)+b'{}'):
            with self.subTest(raw=raw),self.assertRaises(NamedPipeError): PipeChannel(123,FakeTransport(raw)).receive()
    def test_cancellation_rejected(self):
        event=threading.Event(); event.set()
        with self.assertRaises(NamedPipeError): PipeChannel(123,FakeTransport(b'abc')).receive(cancel_event=event)
        with self.assertRaises(NamedPipeError): PipeChannel(123,FakeTransport()).send({"x":1},cancel_event=event)
    def test_transport_timeout_is_propagated(self):
        class TimeoutTransport:
            def read_some(self,*args): raise NamedPipeError('transport timeout')
            def write_some(self,*args): raise NamedPipeError('transport timeout')
        with self.assertRaises(NamedPipeError): PipeChannel(123,TimeoutTransport()).receive()
        with self.assertRaises(NamedPipeError): PipeChannel(123,TimeoutTransport()).send({"x":1})
    def test_invalid_write_progress_rejected(self):
        class BadWrite:
            def read_some(self,*args): return b''
            def write_some(self,*args): return 0
        with self.assertRaises(NamedPipeError): PipeChannel(123,BadWrite()).send({"x":1})
    def test_partial_write_failure_poisons_channel_and_prevents_reuse(self):
        class PartialThenBroken:
            def __init__(self): self.calls=0; self.read_calls=0; self.written=bytearray()
            def read_some(self,*args): self.read_calls+=1; return b""
            def write_some(self,handle,data,timeout,cancel):
                self.calls+=1
                if self.calls==1:
                    count=min(2,len(data)); self.written.extend(data[:count]); return count
                raise OSError("injected transport failure after partial frame")
            def read_some(self,*args): return b""
        transport=PartialThenBroken(); channel=PipeChannel(123,transport)
        with self.assertRaises(OSError): channel.send({"payload":"x"})
        calls=transport.calls
        with self.assertRaisesRegex(NamedPipeError,"poisoned"):
            channel.send({"payload":"second"})
        with self.assertRaisesRegex(NamedPipeError,"poisoned"):
            channel.receive()
        self.assertEqual(transport.calls,calls)
        self.assertEqual(transport.read_calls,0)

    def test_partial_read_failure_poisons_channel_and_prevents_reuse(self):
        class PartialThenBroken:
            def __init__(self): self.calls=0; self.write_calls=0
            def read_some(self,handle,maximum,timeout,cancel):
                self.calls+=1
                if self.calls==1: return b"\x00\x00"
                raise OSError("injected transport failure mid-header")
            def write_some(self,*args): self.write_calls+=1; return 0
        transport=PartialThenBroken(); channel=PipeChannel(123,transport)
        with self.assertRaises(OSError): channel.receive()
        calls=transport.calls
        with self.assertRaisesRegex(NamedPipeError,"poisoned"):
            channel.receive()
        with self.assertRaisesRegex(NamedPipeError,"poisoned"):
            channel.send({"should":"not write"})
        self.assertEqual(transport.calls,calls)
        self.assertEqual(transport.write_calls,0)

    def test_read_deadline_after_partial_header_poisons_channel(self):
        now=[0.0]
        class SlowPartialRead:
            def __init__(self): self.calls=0
            def read_some(self,handle,maximum,timeout,cancel):
                self.calls+=1
                now[0]=1.0
                return b"\x00\x00"
            def write_some(self,*args): return 0
        transport=SlowPartialRead(); channel=PipeChannel(123,transport,clock=lambda:now[0])
        with self.assertRaisesRegex(NamedPipeError,"deadline exceeded"):
            channel.receive(timeout_seconds=0.05)
        calls=transport.calls
        with self.assertRaisesRegex(NamedPipeError,"poisoned"):
            channel.receive()
        self.assertEqual(transport.calls,calls)

    def test_write_deadline_after_partial_frame_poisons_channel(self):
        now=[0.0]
        class SlowPartialWrite:
            def __init__(self): self.calls=0
            def write_some(self,handle,data,timeout,cancel):
                self.calls+=1
                now[0]=1.0
                return min(2,len(data))
            def read_some(self,*args): return b""
        transport=SlowPartialWrite(); channel=PipeChannel(123,transport,clock=lambda:now[0])
        with self.assertRaisesRegex(NamedPipeError,"deadline exceeded"):
            channel.send({"payload":"x"},timeout_seconds=0.05)
        calls=transport.calls
        with self.assertRaisesRegex(NamedPipeError,"poisoned"):
            channel.send({"payload":"second"})
        self.assertEqual(transport.calls,calls)

    def test_invalid_json_frame_poisons_channel_and_discards_following_frames(self):
        good=json.dumps({"ok":True}).encode()
        transport=FakeTransport(self._frame(b"{bad")+self._frame(good))
        channel=PipeChannel(123,transport)
        with self.assertRaises(NamedPipeError): channel.receive()
        remaining=bytes(transport.incoming)
        with self.assertRaisesRegex(NamedPipeError,"poisoned"):
            channel.receive()
        self.assertEqual(bytes(transport.incoming),remaining)

    def test_cancelled_receive_poisons_channel_before_reuse(self):
        event=threading.Event(); event.set()
        transport=FakeTransport(self._frame(b'{"ok":true}'))
        channel=PipeChannel(123,transport)
        with self.assertRaises(NamedPipeError): channel.receive(cancel_event=event)
        remaining=bytes(transport.incoming)
        with self.assertRaisesRegex(NamedPipeError,"poisoned"):
            channel.receive()
        self.assertEqual(bytes(transport.incoming),remaining)

    def test_worker_request_exact_schema_and_pid(self):
        msg={"request_id":"a"*32,"challenge":"b"*64,"worker_pid":55,"payload":{}}
        validate_worker_request(msg,55)
        for bad in ({**msg,"extra":1},{**msg,"worker_pid":56},{**msg,"challenge":"short"}):
            with self.subTest(bad=bad),self.assertRaises(NamedPipeError): validate_worker_request(bad,55)
    def test_gateway_response_is_correlated_and_restricted(self):
        msg={"request_id":"a"*32,"status":"accepted","result":{}}
        validate_gateway_response(msg,"a"*32)
        for bad in ({**msg,"request_id":"b"*32},{**msg,"status":"success"},{**msg,"extra":1}):
            with self.subTest(bad=bad),self.assertRaises(NamedPipeError): validate_gateway_response(bad,"a"*32)
        for bad_status in ([],{},True,1,None):
            with self.subTest(status=bad_status),self.assertRaises(NamedPipeError):
                validate_gateway_response({**msg,"status":bad_status},"a"*32)
        for bad_id in ([],{},True,1,"A"*32,"short"):
            with self.subTest(request_id=bad_id),self.assertRaises(NamedPipeError):
                validate_gateway_response({**msg,"request_id":bad_id},"a"*32)
        for expected in ([],{},True,1,"A"*32,"short"):
            with self.subTest(expected=expected),self.assertRaises(NamedPipeError):
                validate_gateway_response(msg,expected)
    def test_invalid_pipe_channel_limits_rejected(self):
        for limit in (0,MAX_PIPE_FRAME_BYTES+1,True):
            with self.subTest(limit=limit),self.assertRaises(NamedPipeError): PipeChannel(123,FakeTransport(),max_frame_bytes=limit)
        for timeout in (0,31,True):
            with self.subTest(timeout=timeout),self.assertRaises(NamedPipeError): PipeChannel(123,FakeTransport()).receive(timeout_seconds=timeout)


if __name__=="__main__": unittest.main()


class FakeOverlappedApi:
    def __init__(self, *, read_op=None, write_op=None, waits=None, result=None):
        self.read_op=read_op; self.write_op=write_op; self.waits=list(waits or [WAIT_OBJECT_0])
        self.result_value=result or (True,3,0); self.begun=[]; self.cancelled=[]; self.drained=[]; self.closed=[]
    def begin_read(self,handle,maximum):
        self.begun.append(("read",handle,maximum)); return self.read_op or {"immediate":True,"pending":False,"count":3,"buffer":bytearray(b"abc"),"error":0}
    def begin_write(self,handle,data):
        self.begun.append(("write",handle,bytes(data))); return self.write_op or {"immediate":True,"pending":False,"count":len(data),"buffer":bytearray(data),"error":0}
    def wait(self,operation,milliseconds): return self.waits.pop(0) if self.waits else WAIT_OBJECT_0
    def cancel(self,handle,operation): self.cancelled.append((handle,operation)); return True,0
    def drain_after_cancel(self,handle,operation): self.drained.append((handle,operation))
    def result(self,handle,operation): return self.result_value
    def close_operation(self,operation): self.closed.append(operation)

class OverlappedPipeTransportTests(unittest.TestCase):
    def test_immediate_read_and_write_use_supplied_handle(self):
        api=FakeOverlappedApi(); transport=Win32OverlappedPipeTransport(api=api)
        self.assertEqual(transport.read_some(101,8,1.0,threading.Event()),b"abc")
        self.assertEqual(transport.write_some(202,memoryview(b"xyz"),1.0,threading.Event()),3)
        self.assertEqual([x[1] for x in api.begun],[101,202])
        self.assertEqual(len(api.closed),2)

    def test_pending_read_waits_and_uses_completion_result(self):
        op={"immediate":False,"pending":True,"count":0,"buffer":bytearray(b"hello"),"error":997}
        api=FakeOverlappedApi(read_op=op,result=(True,5,0),waits=[WAIT_TIMEOUT,WAIT_OBJECT_0])
        transport=Win32OverlappedPipeTransport(api=api,poll_interval=0.01)
        self.assertEqual(transport.read_some(9,5,1.0,threading.Event()),b"hello")
        self.assertEqual(len(api.closed),1)

    def test_cancelled_pending_operation_is_drained_before_event_close(self):
        op={"immediate":False,"pending":True,"count":0,"buffer":bytearray(b"x"),"error":997}
        api=FakeOverlappedApi(read_op=op)
        transport=Win32OverlappedPipeTransport(api=api)
        event=threading.Event(); event.set()
        with self.assertRaisesRegex(NamedPipeError,"cancelled"):
            transport.read_some(9,1,1.0,event)
        self.assertEqual(len(api.cancelled),1); self.assertEqual(len(api.drained),1); self.assertEqual(len(api.closed),1)

    def test_deadline_pending_operation_is_cancelled_and_drained(self):
        op={"immediate":False,"pending":True,"count":0,"buffer":bytearray(b"x"),"error":997}
        now=[0.0]
        def clock():
            now[0]+=0.1
            return now[0]
        api=FakeOverlappedApi(read_op=op,waits=[WAIT_TIMEOUT])
        transport=Win32OverlappedPipeTransport(api=api,clock=clock,poll_interval=0.01)
        with self.assertRaisesRegex(NamedPipeError,"deadline exceeded"):
            transport.read_some(9,1,0.15,threading.Event())
        self.assertEqual(len(api.cancelled),1); self.assertEqual(len(api.drained),1); self.assertEqual(len(api.closed),1)

    def test_completion_error_is_reported_and_operation_closed(self):
        op={"immediate":False,"pending":True,"count":0,"buffer":bytearray(b"x"),"error":997}
        api=FakeOverlappedApi(read_op=op,result=(False,0,995))
        transport=Win32OverlappedPipeTransport(api=api)
        with self.assertRaisesRegex(NamedPipeError,"completion failed"):
            transport.read_some(9,1,1.0,threading.Event())
        self.assertEqual(len(api.closed),1)

    def test_wait_failure_cancels_and_drains_before_return(self):
        op={"immediate":False,"pending":True,"count":0,"buffer":bytearray(b"x"),"error":997}
        api=FakeOverlappedApi(read_op=op,waits=[WAIT_FAILED])
        transport=Win32OverlappedPipeTransport(api=api)
        with self.assertRaisesRegex(NamedPipeError,"WaitForSingleObject failed"):
            transport.read_some(9,1,1.0,threading.Event())
        self.assertEqual(len(api.cancelled),1); self.assertEqual(len(api.drained),1); self.assertEqual(len(api.closed),1)

    def test_invalid_transport_arguments_rejected_before_native_api(self):
        api=FakeOverlappedApi(); transport=Win32OverlappedPipeTransport(api=api)
        for handle,maximum in ((0,1),(True,1),(9,0),(9,True)):
            with self.subTest(handle=handle,maximum=maximum),self.assertRaises(NamedPipeError):
                transport.read_some(handle,maximum,1.0,threading.Event())
        self.assertEqual(api.begun,[])


class PipeHandleOwnerTests(unittest.TestCase):
    def make_owner(self, *, disconnect=None, close=None):
        calls=[]
        owner=PipeHandleOwner(77,disconnect=disconnect or (lambda h:calls.append(("disconnect",h))),close_handle=close or (lambda h:calls.append(("close",h))))
        return owner,calls

    def test_owner_enforces_exact_handle_and_open_state(self):
        owner,_=self.make_owner()
        with self.assertRaises(NamedPipeError):
            with owner.operation(78): pass
        with owner.operation(77) as handle: self.assertEqual(handle,77)
        self.assertEqual(owner.active_operations,0)

    def test_shutdown_waits_for_active_operation_before_disconnect_and_close(self):
        owner,calls=self.make_owner(); entered=threading.Event(); release=threading.Event()
        def worker():
            with owner.operation(77):
                entered.set(); release.wait(2)
        thread=threading.Thread(target=worker); thread.start(); self.assertTrue(entered.wait(1))
        errors=[]
        def shutdown():
            try: owner.shutdown(2)
            except Exception as exc: errors.append(exc)
        closer=threading.Thread(target=shutdown); closer.start()
        deadline=time.monotonic()+1
        while owner.state==owner.OPEN and time.monotonic()<deadline: time.sleep(0.005)
        self.assertEqual(owner.state,owner.CLOSING)
        self.assertEqual(calls,[])
        self.assertTrue(owner.cancellation_event.is_set())
        with self.assertRaises(NamedPipeError):
            with owner.operation(77): pass
        release.set(); thread.join(1); closer.join(1)
        self.assertEqual(errors,[]); self.assertEqual(owner.state,owner.CLOSED)
        self.assertEqual(calls,[("disconnect",77),("close",77)])

    def test_shutdown_timeout_keeps_handle_owned_and_allows_later_drain(self):
        owner,calls=self.make_owner(); entered=threading.Event(); release=threading.Event()
        def worker():
            with owner.operation(77): entered.set(); release.wait(2)
        thread=threading.Thread(target=worker); thread.start(); self.assertTrue(entered.wait(1))
        with self.assertRaisesRegex(NamedPipeError,"timed out draining"):
            owner.shutdown(0.02)
        self.assertEqual(owner.state,owner.CLOSING); self.assertEqual(calls,[])
        release.set(); thread.join(1); owner.shutdown(1)
        self.assertEqual(owner.state,owner.CLOSED); self.assertEqual(len(calls),2)

    def test_disconnect_failure_quarantines_without_closing_handle(self):
        calls=[]
        def disconnect(h): calls.append(("disconnect",h)); raise OSError("disconnect failed")
        owner,_=self.make_owner(disconnect=disconnect)
        with self.assertRaisesRegex(NamedPipeError,"DisconnectNamedPipe failed"): owner.shutdown(1)
        self.assertEqual(owner.state,owner.QUARANTINED); self.assertEqual(calls,[("disconnect",77)])
        with self.assertRaises(NamedPipeError): owner.shutdown(1)

    def test_close_failure_quarantines_and_never_retries_disconnect_or_close(self):
        calls=[]
        def close(h): calls.append(("close",h)); raise OSError("close failed")
        owner,_=self.make_owner(close=close)
        with self.assertRaisesRegex(NamedPipeError,"CloseHandle failed"): owner.shutdown(1)
        self.assertEqual(owner.state,owner.QUARANTINED)
        self.assertEqual(calls,[("close",77)])
        with self.assertRaises(NamedPipeError): owner.shutdown(1)
        self.assertEqual(calls,[("close",77)])

    def test_successful_shutdown_is_idempotent(self):
        owner,calls=self.make_owner(); owner.shutdown(1); owner.shutdown(1)
        self.assertEqual(owner.state,owner.CLOSED); self.assertEqual(calls,[("disconnect",77),("close",77)])

    def test_transport_uses_owner_lease_and_rejects_mismatched_handle(self):
        owner,calls=self.make_owner(); api=FakeOverlappedApi()
        transport=Win32OverlappedPipeTransport(api=api,owner=owner)
        with self.assertRaises(NamedPipeError): transport.read_some(78,3,1.0,threading.Event())
        self.assertEqual(api.begun,[])
        self.assertEqual(transport.read_some(77,3,1.0,threading.Event()),b"abc")
        self.assertEqual(owner.active_operations,0)
        owner.shutdown(1); self.assertEqual(owner.state,owner.CLOSED)

    def test_owner_shutdown_cancels_and_drains_pending_transport_before_close(self):
        owner,calls=self.make_owner()
        op={"immediate":False,"pending":True,"count":0,"buffer":bytearray(b"abc"),"error":997}
        class SlowWaitApi(FakeOverlappedApi):
            def wait(self,operation,milliseconds):
                time.sleep(0.02)
                return WAIT_TIMEOUT
        api=SlowWaitApi(read_op=op)
        transport=Win32OverlappedPipeTransport(api=api,owner=owner,poll_interval=0.005)
        results=[]
        def reader():
            try: transport.read_some(77,3,2.0,threading.Event())
            except Exception as exc: results.append(exc)
        thread=threading.Thread(target=reader); thread.start()
        deadline=time.monotonic()+1
        while owner.active_operations==0 and time.monotonic()<deadline: time.sleep(0.002)
        self.assertEqual(owner.active_operations,1)
        owner.shutdown(1); thread.join(1)
        self.assertEqual(owner.state,owner.CLOSED)
        self.assertEqual(len(api.cancelled),1); self.assertEqual(len(api.drained),1); self.assertEqual(len(api.closed),1)
        self.assertEqual(len(calls),2); self.assertEqual(len(results),1)


class OwnedPipeTransportTests(unittest.TestCase):
    def test_owner_wrap_combines_external_and_owner_cancellation(self):
        calls=[]
        owner=PipeHandleOwner(91,disconnect=lambda h:calls.append(("disconnect",h)),close_handle=lambda h:calls.append(("close",h)))
        class Transport:
            def read_some(self,handle,maximum,timeout,cancel):
                self.seen=(handle,maximum,cancel.is_set()); return b"x"
            def write_some(self,handle,data,timeout,cancel):
                self.seen=(handle,bytes(data),cancel.is_set()); return len(data)
        raw=Transport(); wrapped=OwnedPipeTransport(owner,raw)
        self.assertEqual(wrapped.read_some(91,1,1.0,threading.Event()),b"x")
        self.assertEqual(raw.seen,(91,1,False))
        event=threading.Event(); event.set()
        self.assertEqual(wrapped.write_some(91,memoryview(b"z"),1.0,event),1)
        self.assertEqual(raw.seen,(91,b"z",True))
        with self.assertRaisesRegex(NamedPipeError,"does not match"):
            wrapped.read_some(92,1,1.0,threading.Event())
        self.assertEqual(owner.active_operations,0)
        owner.close(); self.assertEqual(owner.state,PipeHandleState.CLOSED)

    def test_client_owner_skips_server_disconnect(self):
        calls=[]
        owner=PipeHandleOwner(92,close_handle=lambda h:calls.append(("close",h)),disconnect_required=False)
        owner.close()
        self.assertEqual(calls,[("close",92)])

    def test_disconnect_or_close_failure_quarantines_handle(self):
        for failure in ("disconnect","close"):
            calls=[]
            def disconnect(h):
                calls.append(("disconnect",h))
                if failure=="disconnect": raise OSError("disconnect failed")
            def close(h):
                calls.append(("close",h))
                if failure=="close": raise OSError("close failed")
            owner=PipeHandleOwner(93,disconnect=disconnect,close_handle=close)
            with self.assertRaises(NamedPipeError): owner.close()
            self.assertEqual(owner.state,PipeHandleState.QUARANTINED)
            with self.assertRaises(NamedPipeError): owner.close()
            self.assertEqual(calls,[(("disconnect" if failure=="disconnect" else "disconnect"),93)] if failure=="disconnect" else [("disconnect",93),("close",93)])
