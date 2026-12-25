import threading

import unittest

from unittest.mock import patch



from xg_platform.windows_named_pipe import NamedPipeError

from xg_platform.windows_pipe_connection import ERROR_PIPE_CONNECTED, Win32PipeConnection

from xg_platform.windows_resource_acquisition import PartialOperationRetention

from xg_platform.windows_pipe_transport import ERROR_IO_PENDING, ERROR_OPERATION_ABORTED, ERROR_NOT_FOUND, WAIT_OBJECT_0, WAIT_TIMEOUT





class FakeConnectionApi:

    def __init__(self, mode="immediate", cancel=(True, 0), close_ok=True, disconnect=(True, 0), result_after_cancel="aborted"):

        self.mode=mode; self.cancel_result=cancel; self.close_ok=close_ok; self.result_after_cancel=result_after_cancel

        self.disconnect_result=disconnect; self.calls=[]; self.event=909; self.cancelled=False

    def create_event(self): self.calls.append("create_event"); return self.event

    def new_overlapped(self,event): return {"event":event}

    def start_connect(self,handle,ov):

        self.calls.append("connect")

        if self.mode=="already": return False,ERROR_PIPE_CONNECTED

        if self.mode in {"pending","timeout","timeout_pending","cancel_drain_timeout"}: return False,ERROR_IO_PENDING

        if self.mode=="start_error": return False,5

        return True,0

    def wait_event(self,event,ms):

        self.calls.append("wait")

        if self.mode=="cancel_drain_timeout" or (self.mode=="timeout" and not self.cancelled): return WAIT_TIMEOUT

        return WAIT_OBJECT_0

    def get_result(self,handle,ov,wait):

        self.calls.append(("result",wait))

        if wait: raise AssertionError("unbounded GetOverlappedResult(wait=True) is forbidden")

        if self.mode=="timeout_pending": return False,0,ERROR_IO_PENDING

        if self.cancelled:

            if self.result_after_cancel == "success": return True,0,0

            if self.result_after_cancel == "pending": return False,0,ERROR_IO_PENDING

            if self.result_after_cancel == "other": return False,0,5

            return False,0,ERROR_OPERATION_ABORTED

        return True,0,0

    def cancel(self,handle,ov): self.calls.append("cancel"); self.cancelled=True; return self.cancel_result

    def disconnect_pipe(self,handle): self.calls.append("disconnect"); return self.disconnect_result

    def close_handle(self,handle): self.calls.append(("close",handle)); return self.close_ok





class PipeConnectionLifecycleTests(unittest.TestCase):

    def test_immediate_connect_disconnect_and_close(self):

        api=FakeConnectionApi(); connection=Win32PipeConnection(42,api)

        connection.connect_server(); self.assertEqual(connection.state,"connected")

        connection.disconnect_server(); self.assertEqual(connection.state,"disconnected")

        connection.close_server_handle(); self.assertEqual(connection.state,"closed")

        self.assertEqual(api.calls.count("disconnect"),1)



    def test_already_connected_is_success(self):

        api=FakeConnectionApi("already"); connection=Win32PipeConnection(42,api)

        connection.connect_server(); self.assertEqual(connection.state,"connected")

        self.assertIn(("close",api.event),api.calls)



    def test_pending_connection_completion(self):

        api=FakeConnectionApi("pending"); connection=Win32PipeConnection(42,api)

        connection.connect_server(); self.assertEqual(connection.state,"connected")

        self.assertIn(("result",False),api.calls)



    def test_cancel_pending_connect_drains_before_event_close(self):

        api=FakeConnectionApi("timeout"); cancel=threading.Event(); cancel.set()

        connection=Win32PipeConnection(42,api,poll_seconds=.005)

        with self.assertRaisesRegex(NamedPipeError,"cancelled"): connection.connect_server(timeout_seconds=1,cancel_event=cancel)

        self.assertLess(api.calls.index("cancel"),api.calls.index(("result",False)))

        self.assertLess(api.calls.index(("result",False)),api.calls.index(("close",api.event)))

        self.assertEqual(connection.state,"failed")



    def test_cancel_not_found_completion_race_drains_nonblocking(self):

        api=FakeConnectionApi("timeout",cancel=(False,ERROR_NOT_FOUND))

        cancel=threading.Event(); cancel.set(); connection=Win32PipeConnection(42,api,poll_seconds=.005)

        with self.assertRaises(NamedPipeError): connection.connect_server(cancel_event=cancel)

        self.assertIn(("result",False),api.calls); self.assertIn(("close",api.event),api.calls)



    def test_cancel_not_found_success_marks_terminal_and_releases_operation(self):

        api=FakeConnectionApi("timeout",cancel=(False,ERROR_NOT_FOUND),result_after_cancel="success")

        cancel=threading.Event(); cancel.set(); connection=Win32PipeConnection(61,api,poll_seconds=.005)

        with self.assertRaises(NamedPipeError): connection.connect_server(cancel_event=cancel)

        self.assertFalse(connection._pipe_bundle.active_operations)

        self.assertIn(("close",api.event),api.calls)



    def test_cancel_not_found_aborted_marks_terminal_and_releases_operation(self):

        api=FakeConnectionApi("timeout",cancel=(False,ERROR_NOT_FOUND),result_after_cancel="aborted")

        cancel=threading.Event(); cancel.set(); connection=Win32PipeConnection(62,api,poll_seconds=.005)

        with self.assertRaises(NamedPipeError): connection.connect_server(cancel_event=cancel)

        self.assertFalse(connection._pipe_bundle.active_operations)

        self.assertIn(("close",api.event),api.calls)



    def test_cancel_not_found_unknown_completion_is_quarantined(self):

        api=FakeConnectionApi("timeout",cancel=(False,ERROR_NOT_FOUND),result_after_cancel="other")

        cancel=threading.Event(); cancel.set(); connection=Win32PipeConnection(63,api,poll_seconds=.005)

        with self.assertRaisesRegex(NamedPipeError,"operation retained"):

            connection.connect_server(cancel_event=cancel)

        self.assertTrue(connection._pipe_bundle.active_operations)

        self.assertNotIn(("close",api.event),api.calls)



    def test_cancel_drain_has_a_bounded_deadline_and_retains_unresolved_handles(self):

        api=FakeConnectionApi("cancel_drain_timeout",cancel=(True,0))

        cancel=threading.Event(); cancel.set(); connection=Win32PipeConnection(43,api,poll_seconds=.005)

        with self.assertRaisesRegex(NamedPipeError,"drain deadline exceeded"):

            connection.connect_server(timeout_seconds=1,cancel_event=cancel)

        self.assertNotIn(("close",api.event),api.calls)

        self.assertEqual(connection._quarantine_registry.snapshot()[-1].pipe.pipe_handle,43)

        with self.assertRaisesRegex(NamedPipeError,"kernel connection state is unresolved"):

            connection.close_server_handle()



    def test_unconfirmed_cancel_retains_event_handle(self):

        api=FakeConnectionApi("timeout",cancel=(False,5))

        cancel=threading.Event(); cancel.set(); connection=Win32PipeConnection(42,api,poll_seconds=.005)

        with self.assertRaisesRegex(NamedPipeError,"Pipe/event/OVERLAPPED retained"): connection.connect_server(cancel_event=cancel)

        self.assertEqual(connection._quarantine_registry.snapshot()[-1].pipe.pipe_handle,42)

        self.assertIsNotNone(connection._quarantine_registry.snapshot()[-1].overlapped)

        with self.assertRaisesRegex(NamedPipeError,"kernel connection state is unresolved"):

            connection.close_server_handle()

        self.assertNotIn(("close",api.event),api.calls)



    def test_not_found_but_connect_still_pending_retains_event(self):

        api=FakeConnectionApi("timeout_pending",cancel=(False,ERROR_NOT_FOUND))

        cancel=threading.Event(); cancel.set(); connection=Win32PipeConnection(42,api,poll_seconds=.005)

        with self.assertRaisesRegex(NamedPipeError,"Pipe/event/OVERLAPPED retained"):

            connection.connect_server(cancel_event=cancel)

        self.assertNotIn(("close",api.event),api.calls)

        self.assertEqual(connection._quarantine_registry.snapshot()[-1].pipe.pipe_handle,42)

        self.assertIsNotNone(connection._quarantine_registry.snapshot()[-1].overlapped)

        with self.assertRaisesRegex(NamedPipeError,"kernel connection state is unresolved"):

            connection.close_server_handle()



    def test_start_failure_fails_closed_and_closes_event(self):

        api=FakeConnectionApi("start_error"); connection=Win32PipeConnection(42,api)

        with self.assertRaises(NamedPipeError): connection.connect_server()

        self.assertEqual(connection.state,"failed"); self.assertIn(("close",api.event),api.calls)



    def test_disconnect_failure_and_invalid_lifecycle(self):

        api=FakeConnectionApi(disconnect=(False,5)); connection=Win32PipeConnection(42,api)

        with self.assertRaises(NamedPipeError): connection.disconnect_server()

        self.assertEqual(connection.state,"created")

        connection.connect_server()

        with self.assertRaises(NamedPipeError): connection.close_server_handle()

        with self.assertRaises(NamedPipeError): connection.disconnect_server()

        self.assertEqual(connection.state,"failed")



    def test_close_failure_is_reported(self):

        api=FakeConnectionApi(); connection=Win32PipeConnection(42,api)

        connection.connect_server(); connection.disconnect_server(); api.close_ok=False

        with self.assertRaisesRegex(NamedPipeError,"CloseHandle"): connection.close_server_handle()

        self.assertEqual(connection.state,"failed")



    def test_close_outcome_unknown_never_retries_native_close(self):
        class SideEffectThenRaise(FakeConnectionApi):
            def __init__(self):
                super().__init__()
                self.native_closed = set()
            def close_handle(self, handle):
                if handle != 143:
                    return super().close_handle(handle)
                self.calls.append(("close", handle))
                self.native_closed.add(handle)
                raise KeyboardInterrupt("injected after native close side effect")
        api = SideEffectThenRaise()
        connection = Win32PipeConnection(143, api)
        connection.connect_server(); connection.disconnect_server()
        with self.assertRaises(KeyboardInterrupt):
            connection.close_server_handle()
        self.assertIn(143, api.native_closed)
        self.assertEqual(connection._pipe_bundle.state, "close_outcome_unknown")
        self.assertEqual(connection.state, "close_outcome_unknown")
        with self.assertRaisesRegex(NamedPipeError, "another owner is closing"):
            connection.close_server_handle()
        self.assertEqual(api.calls.count(("close", 143)), 1)

    def test_close_token_retirement_failure_retries_without_second_native_close(self):

        api=FakeConnectionApi(); connection=Win32PipeConnection(142,api)

        connection.connect_server(); connection.disconnect_server()

        token=connection._pipe_bundle.acquisition

        original=token.release

        calls=[]

        def fail_once(expected):

            calls.append(expected)

            if len(calls)==1:

                raise RuntimeError("injected token retirement failure")

            return original(expected)

        token.release=fail_once

        with self.assertRaisesRegex(RuntimeError,"retirement failure"):

            connection.close_server_handle()

        self.assertEqual(connection.state,"closed")

        self.assertEqual(api.calls.count(("close",142)),1)

        self.assertFalse(token.released)

        connection.close_server_handle()

        self.assertTrue(token.released)

        self.assertEqual(api.calls.count(("close",142)),1)





    def test_overlapped_allocation_and_event_close_failure_quarantines_event(self):

        class BrokenApi(FakeConnectionApi):

            def new_overlapped(self,event): raise RuntimeError("allocation")

            def close_handle(self,handle): self.calls.append(("close",handle)); return False

        api=BrokenApi(); connection=Win32PipeConnection(87,api)

        with self.assertRaisesRegex(NamedPipeError,"quarantine"):

            connection.connect_server()

        bundle=connection._quarantine_registry.snapshot()[-1]

        self.assertEqual(bundle.pipe.pipe_handle,87)

        self.assertEqual(bundle.event_handle,api.event)

        self.assertIsNone(bundle.overlapped)

        self.assertEqual(bundle.state,"quarantined")



    def test_bundle_construction_failure_closes_event_and_releases_partial_root(self):

        api=FakeConnectionApi(); connection=Win32PipeConnection(87,api)

        with patch("xg_platform.windows_pipe_connection.OverlappedOperationBundle", side_effect=MemoryError("bundle allocation")):

            with self.assertRaises(MemoryError):

                connection.connect_server()

        self.assertIn(("close",api.event),api.calls)

        self.assertEqual(connection._quarantine_registry.partial_snapshot(),())

        self.assertEqual(connection.state,"failed")



    def test_bundle_construction_failure_retains_refs_until_retry_close(self):

        api=FakeConnectionApi(close_ok=False); connection=Win32PipeConnection(88,api)

        with patch("xg_platform.windows_pipe_connection.OverlappedOperationBundle", side_effect=MemoryError("bundle allocation")):

            with self.assertRaisesRegex(NamedPipeError,"partial resources retained"):

                connection.connect_server()

        records=connection._quarantine_registry.partial_snapshot()

        self.assertEqual(len(records),1)

        record=records[0]

        self.assertIs(record.pipe,connection._pipe_bundle)

        self.assertIs(record.api,api)

        self.assertIsNone(record.buffer)

        self.assertEqual(record.event_handle,api.event)

        self.assertEqual(record.overlapped,{"event":api.event})

        self.assertNotIn("connect",api.calls)

        api.close_ok=True

        self.assertEqual(connection._quarantine_registry.retry_partial_pending(),0)

        self.assertEqual(connection._quarantine_registry.partial_snapshot(),())

        self.assertEqual(api.calls.count(("close",api.event)),2)



    def test_parent_pipe_cannot_close_while_partial_operation_is_retained(self):

        api=FakeConnectionApi(); connection=Win32PipeConnection(89,api)

        partial=PartialOperationRetention(connection._pipe_bundle,api,None,"connect",api.event,{"event":api.event})

        connection._quarantine_registry.register_partial(partial)

        with self.assertRaisesRegex(NamedPipeError,"kernel connection state is unresolved"):

            connection.close_server_handle()

        self.assertNotIn(("close",89),api.calls)

        api.close_ok=True

        self.assertEqual(connection._quarantine_registry.retry_partial_pending(),0)



    def test_close_fence_race_rejects_connect_and_leaves_handle_closable(self):

        api=FakeConnectionApi(); connection=Win32PipeConnection(90,api)

        self.assertTrue(connection._pipe_bundle.request_close())

        with self.assertRaisesRegex(Exception,"closing"):

            connection.connect_server()

        self.assertEqual(connection.state,"failed")

        connection.close_server_handle()

        self.assertEqual(connection.state,"closed")

        self.assertIn(("close",90),api.calls)

        self.assertNotIn("connect",api.calls)



    def test_reconnect_after_disconnect(self):

        api=FakeConnectionApi(); connection=Win32PipeConnection(42,api)

        connection.connect_server(); connection.disconnect_server(); connection.connect_server()

        self.assertEqual(connection.state,"connected")





if __name__=="__main__": unittest.main()

