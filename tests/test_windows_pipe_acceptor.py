import threading
import time
import unittest
from xg_platform.windows_named_pipe import NamedPipeError
from xg_platform.windows_overlapped_pipe import (
    Win32OverlappedPipeAcceptor, WAIT_OBJECT_0, WAIT_TIMEOUT, WAIT_FAILED)
from xg_platform.windows_pipe_handle_owner import PipeHandleOwner

class FakeConnectApi:
    def __init__(self,op=None,waits=None,result=(True,0,0)):
        self.op=op or {"immediate":True,"pending":False,"error":0,"safe_to_close":True}
        self.waits=list(waits or [WAIT_OBJECT_0]);self.result_value=result
        self.begun=[];self.cancelled=[];self.drained=[];self.closed=[]
    def begin_connect(self,handle):self.begun.append(handle);return self.op
    def wait(self,op,ms):return self.waits.pop(0) if self.waits else WAIT_OBJECT_0
    def cancel(self,handle,op):self.cancelled.append((handle,op));return True,0
    def drain_after_cancel(self,handle,op):self.drained.append((handle,op))
    def result(self,handle,op):return self.result_value
    def close_operation(self,op):self.closed.append(op)

class PipeAcceptorTests(unittest.TestCase):
    def test_immediate_connect_success(self):
        api=FakeConnectApi();a=Win32OverlappedPipeAcceptor(api=api,unsafe_without_owner=True)
        self.assertIsNone(a.accept(41,1.0,threading.Event()))
        self.assertEqual(api.begun,[41]);self.assertEqual(len(api.closed),1)
    def test_client_connected_before_connect_named_pipe_call(self):
        api=FakeConnectApi({"immediate":True,"pending":False,"error":535,"safe_to_close":True})
        Win32OverlappedPipeAcceptor(api=api,unsafe_without_owner=True).accept(42,1.0,threading.Event())
        self.assertEqual(len(api.closed),1);self.assertEqual(api.cancelled,[])
    def test_pending_connect_completes(self):
        op={"immediate":False,"pending":True,"error":997,"safe_to_close":False}
        api=FakeConnectApi(op,[WAIT_TIMEOUT,WAIT_OBJECT_0])
        Win32OverlappedPipeAcceptor(api=api,poll_interval=.005,unsafe_without_owner=True).accept(43,1.0,threading.Event())
        self.assertEqual(len(api.closed),1);self.assertEqual(api.cancelled,[])
    def test_cancel_pending_connect_drains_before_event_close(self):
        op={"immediate":False,"pending":True,"error":997,"safe_to_close":False}
        api=FakeConnectApi(op)
        ev=threading.Event();ev.set()
        with self.assertRaisesRegex(NamedPipeError,"cancelled"):
            Win32OverlappedPipeAcceptor(api=api,unsafe_without_owner=True).accept(44,1.0,ev)
        self.assertEqual(len(api.cancelled),1);self.assertEqual(len(api.drained),1);self.assertEqual(len(api.closed),1)
    def test_deadline_cancels_and_drains(self):
        op={"immediate":False,"pending":True,"error":997,"safe_to_close":False}
        now=[0.0]
        def clock():now[0]+=.1;return now[0]
        api=FakeConnectApi(op,[WAIT_TIMEOUT])
        with self.assertRaisesRegex(NamedPipeError,"deadline exceeded"):
            Win32OverlappedPipeAcceptor(api=api,clock=clock,poll_interval=.005,unsafe_without_owner=True).accept(45,.15,threading.Event())
        self.assertEqual(len(api.cancelled),1);self.assertEqual(len(api.drained),1);self.assertEqual(len(api.closed),1)
    def test_completion_failure_reported(self):
        op={"immediate":False,"pending":True,"error":997,"safe_to_close":False}
        api=FakeConnectApi(op,result=(False,0,995))
        with self.assertRaisesRegex(NamedPipeError,"completion failed"):
            Win32OverlappedPipeAcceptor(api=api,unsafe_without_owner=True).accept(46,1.0,threading.Event())
        self.assertEqual(len(api.closed),1)
    def test_owner_lease_blocks_teardown_until_accept_drained(self):
        calls=[];owner=PipeHandleOwner(47,disconnect=lambda h:calls.append("disconnect"),close_handle=lambda h:calls.append("close"))
        op={"immediate":False,"pending":True,"error":997,"safe_to_close":False}
        class SlowApi(FakeConnectApi):
            def wait(self,operation,ms):time.sleep(.02);return WAIT_TIMEOUT
        api=SlowApi(op)
        acceptor=Win32OverlappedPipeAcceptor(api=api,owner=owner,poll_interval=.005)
        outcome=[]
        def run():
            try:acceptor.accept(47,2.0,threading.Event())
            except Exception as e:outcome.append(e)
        t=threading.Thread(target=run);t.start()
        deadline=time.monotonic()+1
        while owner.active_operations==0 and time.monotonic()<deadline:time.sleep(.002)
        self.assertEqual(owner.active_operations,1)
        owner.close(1);t.join(1)
        self.assertEqual(owner.state,owner.CLOSED);self.assertEqual(calls,["disconnect","close"])
        self.assertEqual(len(api.cancelled),1);self.assertEqual(len(api.drained),1);self.assertEqual(len(api.closed),1)
        self.assertEqual(len(outcome),1)
    def test_owner_mismatch_and_invalid_timeout_rejected_before_api(self):
        api=FakeConnectApi();owner=PipeHandleOwner(48,disconnect=lambda h:None,close_handle=lambda h:None)
        acceptor=Win32OverlappedPipeAcceptor(api=api,owner=owner)
        for args in ((49,1.0,threading.Event()),(48,0,threading.Event()),(True,1.0,threading.Event())):
            with self.assertRaises(NamedPipeError):acceptor.accept(*args)
        self.assertEqual(api.begun,[])

if __name__=="__main__":unittest.main()
