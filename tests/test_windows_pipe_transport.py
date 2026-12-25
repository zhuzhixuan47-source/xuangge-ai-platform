import threading, unittest
from unittest.mock import patch
from xg_platform.windows_named_pipe import NamedPipeError
from xg_platform.windows_pipe_transport import (Win32OverlappedTransport,ERROR_IO_PENDING,ERROR_OPERATION_ABORTED,ERROR_NOT_FOUND,WAIT_OBJECT_0,WAIT_TIMEOUT)

class FakeApi:
    def __init__(self, mode="pending_success", close_ok=True, cancel_ok=True, cancel_error=5):
        self.mode=mode; self.close_ok=close_ok; self.cancel_ok=cancel_ok; self.cancel_error=cancel_error; self.calls=[]; self.event=99
    def create_event(self): self.calls.append("create_event"); return self.event
    def new_overlapped(self,event): return {"event":event}
    def start_read(self,h,b,o):
        self.calls.append("start_read")
        if self.mode=="immediate": b[:3]=b"abc"; return True,3
        if self.mode=="start_error": return False,5
        return False,ERROR_IO_PENDING
    def start_write(self,h,b,o):
        self.calls.append("start_write")
        if self.mode=="immediate": return True,len(b)
        return False,ERROR_IO_PENDING
    def wait_event(self,e,ms):
        self.calls.append(("wait",ms))
        if self.mode=="pending_timeout": return WAIT_TIMEOUT
        return WAIT_OBJECT_0
    def get_result(self,h,o,wait):
        self.calls.append(("result",wait))
        if wait: return False,0,ERROR_OPERATION_ABORTED
        if self.mode=="notfound_pending": return False,0,ERROR_IO_PENDING
        return True,3,0
    def cancel(self,h,o): self.calls.append("cancel"); return self.cancel_ok,(0 if self.cancel_ok else self.cancel_error)
    def close_handle(self,h): self.calls.append("close"); return self.close_ok

class OverlappedTransportTests(unittest.TestCase):
    def test_immediate_read_and_write(self):
        api=FakeApi("immediate"); t=Win32OverlappedTransport(api)
        self.assertEqual(t.read_some(1,8,1,threading.Event()),b"abc")
        self.assertEqual(t.write_some(1,memoryview(b"hello"),1,threading.Event()),5)
        self.assertEqual(api.calls.count("close"),2)
    def test_pending_completion(self):
        api=FakeApi(); t=Win32OverlappedTransport(api)
        self.assertEqual(t.read_some(1,8,1,threading.Event()),b"\0\0\0")
        self.assertIn(("result",False),api.calls); self.assertNotIn("cancel",api.calls)
    def test_start_failure_closes_event(self):
        api=FakeApi("start_error")
        with self.assertRaises(NamedPipeError): Win32OverlappedTransport(api).read_some(1,8,1,threading.Event())
        self.assertIn("close",api.calls)
    def test_pending_cancel_drains_before_close(self):
        api=FakeApi("pending_timeout"); event=threading.Event(); event.set()
        with self.assertRaises(NamedPipeError): Win32OverlappedTransport(api,poll_seconds=.005).read_some(1,8,.01,event)
        self.assertLess(api.calls.index("cancel"),api.calls.index(("result",False)))
        self.assertLess(api.calls.index(("result",False)),api.calls.index("close"))
        self.assertNotIn(("result",True),api.calls)
    def test_event_close_failure_is_reported(self):
        api=FakeApi("immediate",close_ok=False)
        with self.assertRaisesRegex(NamedPipeError,"CloseHandle"): Win32OverlappedTransport(api).write_some(1,memoryview(b"x"),1,threading.Event())
    def test_cancel_race_completion_wins(self):
        api=FakeApi("pending_timeout",cancel_ok=False,cancel_error=ERROR_NOT_FOUND); event=threading.Event(); event.set()
        # ERROR_NOT_FOUND means completion won the cancellation race; query without blocking.
        with self.assertRaises(NamedPipeError): Win32OverlappedTransport(api,poll_seconds=.005).read_some(1,8,.01,event)
        self.assertIn(("result",False),api.calls); self.assertIn("close",api.calls)
    def test_cancel_failure_does_not_close_event_with_io_pending(self):
        api=FakeApi("pending_timeout",cancel_ok=False,cancel_error=5); event=threading.Event(); event.set()
        transport=Win32OverlappedTransport(api,poll_seconds=.005)
        with self.assertRaisesRegex(NamedPipeError,"retained"):
            transport.read_some(1,8,.01,event)
        self.assertNotIn("close",api.calls)
    def test_cancel_not_found_is_treated_as_completion_race(self):
        api=FakeApi("pending_timeout",cancel_ok=False,cancel_error=ERROR_NOT_FOUND); event=threading.Event(); event.set()
        with self.assertRaises(NamedPipeError): Win32OverlappedTransport(api,poll_seconds=.005).read_some(1,8,.01,event)
        self.assertIn(("result",False),api.calls); self.assertIn("close",api.calls)
    def test_not_found_with_still_pending_io_retains_event(self):
        api=FakeApi("notfound_pending",cancel_ok=False,cancel_error=ERROR_NOT_FOUND)
        event=threading.Event(); event.set()
        transport=Win32OverlappedTransport(api,poll_seconds=.005)
        with self.assertRaisesRegex(NamedPipeError,"retained"):
            transport.read_some(1,8,.01,event)
        self.assertNotIn("close",api.calls)
        self.assertEqual(transport._quarantine_registry.snapshot()[-1].pipe.pipe_handle,1)
        self.assertIsNotNone(transport._quarantine_registry.snapshot()[-1].overlapped)
        self.assertIsNotNone(transport._quarantine_registry.snapshot()[-1].buffer)


    def test_overlapped_allocation_and_event_close_failure_quarantines_event(self):
        class BrokenApi(FakeApi):
            def new_overlapped(self, event): raise RuntimeError("allocation")
            def close_handle(self, handle): self.calls.append("close"); return False
        api=BrokenApi("immediate")
        transport=Win32OverlappedTransport(api)
        with self.assertRaisesRegex(NamedPipeError,"quarantine"):
            transport.read_some(77,8,1,threading.Event())
        bundle=transport._quarantine_registry.snapshot()[-1]
        self.assertEqual(bundle.pipe.pipe_handle,77)
        self.assertEqual(bundle.event_handle,api.event)
        self.assertIsNone(bundle.overlapped)
        self.assertEqual(bundle.state,"quarantined")

    def test_bundle_construction_failure_closes_event_and_releases_partial_root(self):
        api=FakeApi("immediate")
        transport=Win32OverlappedTransport(api)
        with patch("xg_platform.windows_pipe_transport.OverlappedOperationBundle", side_effect=MemoryError("bundle allocation")):
            with self.assertRaises(MemoryError):
                transport.read_some(77,8,1,threading.Event())
        self.assertIn("close",api.calls)
        self.assertEqual(transport._quarantine_registry.partial_snapshot(),())

    def test_bundle_construction_failure_retains_all_refs_until_retry_close(self):
        api=FakeApi("immediate",close_ok=False)
        transport=Win32OverlappedTransport(api)
        buffer=bytearray(b"payload")
        with patch("xg_platform.windows_pipe_transport.OverlappedOperationBundle", side_effect=MemoryError("bundle allocation")):
            with self.assertRaisesRegex(NamedPipeError,"partial resources retained"):
                transport._perform(77,buffer,False,1,threading.Event())
        records=transport._quarantine_registry.partial_snapshot()
        self.assertEqual(len(records),1)
        record=records[0]
        self.assertIs(record.pipe,transport._pipe_bundles[77])
        self.assertIs(record.api,api)
        self.assertIs(record.buffer,buffer)
        self.assertEqual(record.event_handle,api.event)
        self.assertEqual(record.overlapped,{"event":api.event})
        self.assertNotIn("start_read",api.calls)
        api.close_ok=True
        self.assertEqual(transport._quarantine_registry.retry_partial_pending(),0)
        self.assertEqual(transport._quarantine_registry.partial_snapshot(),())
        self.assertEqual(api.calls.count("close"),2)

    def test_invalid_pipe_handle_is_rejected_before_event_creation(self):
        api=FakeApi("immediate")
        transport=Win32OverlappedTransport(api)
        for handle in (0, -1, True, "1"):
            with self.subTest(handle=handle), self.assertRaises(NamedPipeError):
                transport.read_some(handle, 8, 1, threading.Event())
        self.assertNotIn("create_event", api.calls)

    def test_invalid_poll_interval_rejected(self):
        for value in (0,.001,1,True):
            with self.subTest(value=value),self.assertRaises(NamedPipeError): Win32OverlappedTransport(FakeApi(),poll_seconds=value)

if __name__=="__main__": unittest.main()
