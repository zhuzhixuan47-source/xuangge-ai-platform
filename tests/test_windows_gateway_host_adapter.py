from __future__ import annotations

import io
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from xg_platform.gateway_service_host import GatewayHostError, GatewayServiceHost
from xg_platform.windows_gateway_host_adapter import Win32GatewayHostAdapter
from xg_platform.windows_suspended_process import ResourceAcquisition, SuspendedProcessAcquisitionError
from xg_platform.windows_resource_acquisition import (OverlappedOperationBundle, PartialOperationRetention,
    PartialPipeAcquisitionError, PipeResourceBundle, ResourceAcquisition as PipeResourceAcquisition,
    ResourceAcquisitionError)

SERVICE_SID = "S-1-5-80-111-222-333-444-555"


class FakeStdin:
    def __init__(self): self.data=bytearray(); self.closed=False
    def write(self, data):
        if self.closed: raise ValueError("closed")
        self.data.extend(data); return len(data)
    def flush(self): pass
    def close(self): self.closed=True


class FakeHandle:
    def __init__(self): self.closed=False
    def Close(self): self.closed=True


class FakeProcess:
    def __init__(self, pid=5001):
        self.pid=pid
        self._native=SimpleNamespace(process_handle=501,thread_handle=502)
        self.stdin=FakeStdin(); self.stdout=io.BytesIO(b'{"status":"success","output":"adapter-result"}\n')
        self._handle=FakeHandle(); self.killed=False
    def close_thread_handle(self): self._native.thread_handle=0
    def kill(self): self.killed=True
    def wait(self, timeout=None): return 0


class FakeLauncher:
    def __init__(self): self.resumed=[]; self.partial_cleanup_result=True; self.partial_cleanups=[]
    def resume(self,native):
        self.resumed.append(native.thread_handle); native.thread_handle=0
    def cleanup_partial_result(self, acquisition):
        self.partial_cleanups.append(acquisition)
        if self.partial_cleanup_result:
            acquisition.resource.process_handle=0
            acquisition.resource.thread_handle=0
            acquisition.release("adapter")
            return True
        return False


class FakeJob:
    def __init__(self): self.handle=700; self.assigned=[]; self.active=1; self.closed=False
    def assign_handle(self,handle): self.assigned.append(handle)
    def terminate(self,code): self.active=0; return True
    def active_processes(self): return self.active
    def close_handle_confirmed(self): self.closed=True; return True


class FakePipeApi:
    def __init__(self): self.created=[]; self.closed=[]
    def create_server_pipe(self,name,sid): self.created.append((name,sid)); return 900
    def get_client_pid(self,handle): return 5001
    def get_server_pid(self,handle): return 4001
    def close(self,handle): self.closed.append(handle); return True


class FakeIdentityApi:
    def resolve_account_sid(self,name): return SERVICE_SID
    def process_has_sid(self,pid,sid): return sid==SERVICE_SID and pid>0


class FakeConnection:
    def __init__(self,handle): self.handle=handle; self.state="created"; self.disconnected=False; self.closed=False
    def connect_server(self,timeout_seconds): self.state="connected"
    def disconnect_server(self): self.disconnected=True; self.state="disconnected"
    def close_server_handle(self): self.closed=True; self.state="closed"


class Win32GatewayHostAdapterTests(unittest.TestCase):
    def _adapter(self, *, allow=True, max_output_chars=100_000, stdout=None):
        root=Path(__file__).resolve().parents[1]
        process=FakeProcess();
        if stdout is not None: process.stdout=stdout
        launcher=FakeLauncher(); job=FakeJob(); pipe=FakePipeApi(); identity=FakeIdentityApi()
        calls=[]
        def process_factory(command, *, cwd, environment, launcher):
            calls.append((list(command),cwd,dict(environment),launcher))
            return process
        adapter=Win32GatewayHostAdapter(
            project_root=root, allow_process_creation=allow, max_output_chars=max_output_chars,
            process_factory=process_factory, process_launcher=launcher,
            job_factory=lambda:job, pipe_api=pipe,
            connection_factory=FakeConnection, identity_api=identity,
            transport=object(),
        )
        return adapter,process,launcher,job,pipe,calls


    def test_adapter_retry_count_includes_retained_partial_operations(self):
        adapter, _, _, _, _, _ = self._adapter()
        pipe = PipeResourceBundle(9901, object())
        class Api:
            def __init__(self): self.close_ok = False; self.calls = []
            def close_handle(self, handle):
                self.calls.append(handle)
                return self.close_ok
        api = Api()
        partial = PartialOperationRetention(pipe, api, bytearray(b"held"), "read", 9902, {"event": 9902})
        adapter._pipe_quarantine.register_partial(partial)

        self.assertEqual(adapter.retry_unresolved_resource_cleanup(), 1)
        self.assertEqual(adapter._pipe_quarantine.partial_snapshot(), (partial,))
        self.assertEqual(api.calls, [9902])

        api.close_ok = True
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(), 0)
        self.assertEqual(adapter._pipe_quarantine.partial_snapshot(), ())
        self.assertEqual(api.calls, [9902, 9902])


    def test_pipe_bundle_is_owned_by_adapter_and_shared_with_connection(self):
        adapter,_,_,_,pipe,_=self._adapter()
        handle=adapter.create_session_pipe("pipe-name",SERVICE_SID)
        bundle=adapter._pipe_bundles[handle]
        self.assertEqual(bundle.acquisition.owner,"adapter")
        connection=adapter.prepare_pipe_connection(handle)
        self.assertIs(connection._pipe_bundle,bundle)
        self.assertTrue(adapter.close_pipe(handle,connection))
        self.assertTrue(bundle.acquisition.released)
        self.assertNotIn(handle,adapter._pipe_bundles)

    def test_concurrent_close_requests_claim_one_native_close(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        handle = adapter.create_session_pipe("pipe-close-race", SERVICE_SID)
        entered = threading.Event()
        release = threading.Event()
        original_close = pipe.close
        def blocking_close(value):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test close gate timed out")
            return original_close(value)
        pipe.close = blocking_close
        results = []
        first = threading.Thread(target=lambda: results.append(adapter.close_pipe(handle)))
        first.start()
        self.assertTrue(entered.wait(1))
        second = threading.Thread(target=lambda: results.append(adapter.close_pipe(handle)))
        second.start()
        second.join(1)
        self.assertFalse(second.is_alive())
        self.assertEqual(results, [False])
        release.set()
        first.join(1)
        self.assertFalse(first.is_alive())
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(pipe.closed.count(handle), 1)
        self.assertNotIn(handle, adapter._pipe_bundles)

    def test_pipe_token_retirement_failure_retries_without_second_native_close(self):
        adapter,_,_,_,pipe,_=self._adapter()
        handle=adapter.create_session_pipe("pipe-token-retry",SERVICE_SID)
        bundle=adapter._pipe_bundles[handle]
        token=bundle.acquisition
        original=token.release
        calls=[]
        def fail_once(expected):
            calls.append(expected)
            if len(calls)==1:
                raise RuntimeError("injected adapter token retirement failure")
            return original(expected)
        token.release=fail_once
        self.assertFalse(adapter.close_pipe(handle))
        self.assertEqual(bundle.state,"closed")
        self.assertFalse(token.released)
        self.assertEqual(pipe.closed.count(handle),1)
        self.assertTrue(adapter.close_pipe(handle))
        self.assertTrue(token.released)
        self.assertEqual(pipe.closed.count(handle),1)
        self.assertNotIn(handle,adapter._pipe_bundles)

    def test_pipe_bundle_transfer_failure_and_close_failure_are_quarantined(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        pipe.close = lambda handle: False
        with patch("xg_platform.windows_gateway_host_adapter.PipeResourceBundle") as bundle_type:
            real_bundle = __import__("xg_platform.windows_resource_acquisition", fromlist=["PipeResourceBundle"]).PipeResourceBundle
            bundle = real_bundle(900, pipe)
            bundle_type.side_effect = lambda *a, **k: bundle
            bundle.acquisition.transfer = lambda *_: (_ for _ in ()).throw(RuntimeError("transfer"))
            with self.assertRaises(RuntimeError): adapter.create_session_pipe("pipe", SERVICE_SID)
        record = adapter._unresolved[-1]
        self.assertEqual(record["kind"], "pipe_partial_acquisition")
        self.assertIs(record["resource"], bundle)
        self.assertIs(record["acquisition"], bundle.acquisition)
        self.assertFalse(record["handle_alias"])

    def test_pipe_transfer_failure_close_confirmed_releases_actual_current_owner_token(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        real_bundle = __import__("xg_platform.windows_resource_acquisition", fromlist=["PipeResourceBundle"]).PipeResourceBundle
        bundle = real_bundle(900, pipe)
        with patch("xg_platform.windows_gateway_host_adapter.PipeResourceBundle", return_value=bundle):
            bundle.acquisition.transfer = lambda *_: (_ for _ in ()).throw(RuntimeError("transfer"))
            with self.assertRaises(RuntimeError):
                adapter.create_session_pipe("pipe", SERVICE_SID)
        self.assertTrue(bundle.acquisition.released)
        self.assertEqual(adapter.unresolved_resource_count(), 0)

    def test_pipe_partial_acquisition_cleanup_retries_after_close_failure(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        real_bundle = __import__("xg_platform.windows_resource_acquisition", fromlist=["PipeResourceBundle"]).PipeResourceBundle
        bundle = real_bundle(900, pipe)
        pipe.close = lambda handle: False
        original_transfer = bundle.acquisition.transfer
        with patch("xg_platform.windows_gateway_host_adapter.PipeResourceBundle", return_value=bundle):
            bundle.acquisition.transfer = lambda *_: (_ for _ in ()).throw(RuntimeError("transfer"))
            with self.assertRaises(PartialPipeAcquisitionError):
                adapter.create_session_pipe("pipe", SERVICE_SID)
        self.assertEqual(adapter.unresolved_resource_count(), 1)
        self.assertFalse(bundle.acquisition.released)
        bundle.acquisition.transfer = original_transfer
        pipe.close = lambda handle: True
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(), 0)
        self.assertTrue(bundle.acquisition.released)

    def test_initial_partial_pipe_close_runtime_error_is_quarantined_without_retry(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        real_bundle = __import__("xg_platform.windows_resource_acquisition", fromlist=["PipeResourceBundle"]).PipeResourceBundle
        bundle = real_bundle(900, pipe)
        calls=[]
        def close_after_side_effect(handle):
            calls.append(handle)
            pipe.closed.append(handle)
            raise RuntimeError("close side effect then RuntimeError")
        pipe.close=close_after_side_effect
        with patch("xg_platform.windows_gateway_host_adapter.PipeResourceBundle", return_value=bundle):
            bundle.acquisition.transfer=lambda *_: (_ for _ in ()).throw(RuntimeError("transfer failed"))
            with self.assertRaises(PartialPipeAcquisitionError):
                adapter.create_session_pipe("pipe", SERVICE_SID)
        record=adapter._unresolved[-1]
        self.assertTrue(record["handle_alias"])
        self.assertIs(record["resource"],bundle)
        self.assertIs(record["acquisition"],bundle.acquisition)
        self.assertFalse(bundle.acquisition.released)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(calls,[900])

    def test_initial_partial_pipe_close_keyboard_interrupt_is_quarantined_before_propagation(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        real_bundle = __import__("xg_platform.windows_resource_acquisition", fromlist=["PipeResourceBundle"]).PipeResourceBundle
        bundle = real_bundle(901, pipe)
        calls=[]
        def close_after_side_effect(handle):
            calls.append(handle)
            pipe.closed.append(handle)
            raise KeyboardInterrupt("close side effect then interrupt")
        pipe.close=close_after_side_effect
        with patch("xg_platform.windows_gateway_host_adapter.PipeResourceBundle", return_value=bundle):
            bundle.acquisition.transfer=lambda *_: (_ for _ in ()).throw(RuntimeError("transfer failed"))
            with self.assertRaises(KeyboardInterrupt):
                adapter.create_session_pipe("pipe", SERVICE_SID)
        record=adapter._unresolved[-1]
        self.assertTrue(record["handle_alias"])
        self.assertIs(record["resource"],bundle)
        self.assertIs(record["acquisition"],bundle.acquisition)
        self.assertFalse(bundle.acquisition.released)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(calls,[900])

    def test_pipe_bundle_construction_failure_is_structured_and_retryable(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        pipe.close = lambda handle: False
        with patch("xg_platform.windows_gateway_host_adapter.PipeResourceBundle", side_effect=ValueError("bundle")):
            with self.assertRaises(PartialPipeAcquisitionError) as caught:
                adapter.create_session_pipe("pipe", SERVICE_SID)
        self.assertIsNotNone(caught.exception.acquisition)
        self.assertEqual(adapter.unresolved_resource_count(), 1)
        pipe.close = lambda handle: True
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(), 0)
        self.assertTrue(caught.exception.acquisition.released)

    def test_adapter_retry_maintenance_drains_and_closes_quarantined_connect_event(self):
        adapter, _, _, _, _, _ = self._adapter()
        pipe = __import__("xg_platform.windows_resource_acquisition", fromlist=["PipeResourceBundle"]).PipeResourceBundle(990, object())
        operation = OverlappedOperationBundle(pipe, 991, object(), None, "connect")
        operation.state = "submitted"
        operation.kernel_submitted = True
        class Api:
            def __init__(self): self.queries=0; self.closed=[]
            def get_result(self, handle, overlapped, wait): self.queries+=1; return (False,0,995)
            def close_handle(self, handle): self.closed.append(handle); return True
        api=Api(); adapter._connection_api=api
        adapter._pipe_quarantine.register(operation)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(), 0)
        self.assertEqual(api.queries,1)
        self.assertEqual(api.closed,[991])
        self.assertTrue(operation.acquisition.released)
        self.assertFalse(pipe.active_operations)
        self.assertFalse(pipe.unresolved_operations)

    def test_duplicate_pipe_handle_is_quarantined_without_closing_existing_owner(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        first = adapter.create_session_pipe("pipe-a", SERVICE_SID)
        with self.assertRaisesRegex(GatewayHostError, "duplicate Pipe handle"):
            adapter.create_session_pipe("pipe-b", SERVICE_SID)
        self.assertEqual(first, 900)
        self.assertEqual(pipe.closed, [])
        self.assertEqual(adapter._unresolved[-1]["kind"], "pipe_duplicate_handle")

    def test_unresolved_cleanup_interruption_quarantines_current_and_requeues_rest(self):
        adapter, _, _, _, _, _ = self._adapter()
        interrupted_job = FakeJob()
        interrupted_token = ResourceAcquisition(interrupted_job, "adapter")
        interrupted_calls = []
        def side_effect_then_interrupt():
            interrupted_calls.append("close")
            interrupted_job.closed = True
            raise KeyboardInterrupt("injected after native close side effect")
        interrupted_job.close_handle_confirmed = side_effect_then_interrupt
        retry_job = FakeJob()
        retry_token = ResourceAcquisition(retry_job, "adapter")
        first = {"kind": "job_acquisition", "resource": interrupted_token,
                 "reason": "first cleanup", "handle_alias": False}
        second = {"kind": "job_acquisition", "resource": retry_token,
                  "reason": "second cleanup", "handle_alias": False}
        adapter._unresolved.extend((first, second))

        with self.assertRaises(KeyboardInterrupt):
            adapter.retry_unresolved_resource_cleanup()
        self.assertEqual(interrupted_calls, ["close"])
        self.assertTrue(interrupted_job.closed)
        self.assertEqual(len(adapter._unresolved), 2)
        retained_first = adapter._unresolved[0]
        self.assertIs(retained_first["resource"], interrupted_token)
        self.assertTrue(retained_first["handle_alias"])
        self.assertIn("unknown native outcome", retained_first["reason"])
        self.assertIs(adapter._unresolved[1]["resource"], retry_token)
        self.assertFalse(retry_token.released)

        self.assertEqual(adapter.retry_unresolved_resource_cleanup(), 1)
        self.assertEqual(interrupted_calls, ["close"])
        self.assertTrue(retry_job.closed)
        self.assertTrue(retry_token.released)
        self.assertEqual(len(adapter._unresolved), 1)
        self.assertIs(adapter._unresolved[0]["resource"], interrupted_token)

    def test_unresolved_job_runtime_error_after_close_side_effect_is_quarantined(self):
        adapter, _, _, _, _, _ = self._adapter()
        job = FakeJob(); token = ResourceAcquisition(job, "adapter"); calls=[]
        def side_effect_then_error():
            calls.append("close"); job.closed=True
            raise RuntimeError("native close side effect then ordinary exception")
        job.close_handle_confirmed = side_effect_then_error
        adapter._unresolved.append({"kind":"job_acquisition","resource":token,"handle_alias":False})
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(), 1)
        self.assertEqual(calls,["close"]); self.assertTrue(job.closed)
        self.assertFalse(token.released)
        self.assertTrue(adapter._unresolved[0]["handle_alias"])
        self.assertIn("unknown native outcome",adapter._unresolved[0]["reason"])
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(calls,["close"])

    def test_pipe_partial_close_runtime_error_after_side_effect_is_quarantined(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        bundle = PipeResourceBundle(930, pipe)
        token = bundle.acquisition; calls=[]
        def side_effect_then_error(handle):
            calls.append(handle); pipe.closed.append(handle)
            raise RuntimeError("CloseHandle side effect then OSError-like failure")
        pipe.close = side_effect_then_error
        adapter._unresolved.append({"kind":"pipe_partial_acquisition","resource":bundle,
            "acquisition":token,"api":pipe,"handle_alias":False})
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(calls,[930]); self.assertFalse(token.released)
        self.assertTrue(adapter._unresolved[0]["handle_alias"])
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(calls,[930])

    def test_pipe_bundle_construction_close_runtime_error_after_side_effect_is_quarantined(self):
        adapter, _, _, _, pipe, _ = self._adapter()
        raw={"handle":931,"api":pipe}; token=PipeResourceAcquisition(raw,"adapter"); calls=[]
        def side_effect_then_error(handle):
            calls.append(handle); pipe.closed.append(handle)
            raise RuntimeError("CloseHandle side effect then RuntimeError")
        pipe.close=side_effect_then_error
        adapter._unresolved.append({"kind":"pipe_bundle_construction_failed","resource":raw,
            "acquisition":token,"handle_alias":False})
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(calls,[931]); self.assertFalse(token.released)
        self.assertTrue(adapter._unresolved[0]["handle_alias"])
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(calls,[931])

    def test_job_close_unknown_outcome_is_quarantined_without_retry(self):
        adapter, _, _, _, _, _ = self._adapter()
        job = FakeJob()
        handle = job.handle
        token = ResourceAcquisition(job, "adapter")
        adapter._jobs[handle] = job
        adapter._job_acquisitions[handle] = token
        native_calls = []
        def side_effect_then_interrupt():
            native_calls.append(handle)
            job.closed = True
            raise KeyboardInterrupt("injected after Job CloseHandle side effect")
        job.close_handle_confirmed = side_effect_then_interrupt

        with self.assertRaises(KeyboardInterrupt):
            adapter.close_job(handle)
        self.assertEqual(native_calls, [handle])
        self.assertTrue(job.closed)
        self.assertIn(handle, adapter._jobs)
        self.assertIs(adapter._job_acquisitions[handle], token)
        self.assertFalse(token.released)
        self.assertIn(handle, adapter._job_close_unknown)

        self.assertFalse(adapter.close_job(handle))
        self.assertEqual(native_calls, [handle])
        self.assertIn(handle, adapter._jobs)
        self.assertFalse(token.released)

    def test_unresolved_cleanup_maintenance_is_serialized(self):
        adapter, _, _, _, _, _ = self._adapter()
        job = FakeJob()
        token = ResourceAcquisition(job, "adapter")
        entered = threading.Event(); release = threading.Event(); calls = []
        def blocked_close():
            calls.append("close")
            entered.set()
            if not release.wait(2):
                raise RuntimeError("maintenance test barrier timed out")
            job.closed = True
            return True
        job.close_handle_confirmed = blocked_close
        adapter._unresolved.append({"kind": "job_acquisition", "resource": token,
                                    "reason": "serialized maintenance", "handle_alias": False})
        results = []
        first = threading.Thread(target=lambda: results.append(adapter.retry_unresolved_resource_cleanup()))
        first.start()
        self.assertTrue(entered.wait(1))
        second_result = adapter.retry_unresolved_resource_cleanup()
        self.assertEqual(second_result, 1)
        self.assertEqual(calls, ["close"])
        release.set(); first.join(2)
        self.assertFalse(first.is_alive())
        self.assertEqual(results, [0])
        self.assertTrue(job.closed)
        self.assertTrue(token.released)
        self.assertEqual(adapter._unresolved, [])

    def test_adapter_close_outcome_unknown_retains_bundle_and_never_retries(self):
        adapter, _, _, _, pipe_api, _ = self._adapter()
        handle = adapter.create_session_pipe("pipe-unknown-close", SERVICE_SID)
        bundle = adapter._pipe_bundles[handle]
        original_close = pipe_api.close
        native_closed = []
        def side_effect_then_raise(value):
            native_closed.append(value)
            original_close(value)
            raise KeyboardInterrupt("injected after native close side effect")
        pipe_api.close = side_effect_then_raise
        with self.assertRaises(KeyboardInterrupt):
            adapter.close_pipe(handle)
        self.assertEqual(native_closed, [handle])
        self.assertEqual(bundle.state, "close_outcome_unknown")
        self.assertIn(handle, adapter._pipe_bundles)
        pipe_api.close = original_close
        self.assertFalse(adapter.close_pipe(handle))
        self.assertEqual(native_closed, [handle])
        self.assertIn(handle, adapter._pipe_bundles)

    def test_connection_close_races_adapter_close_across_both_entrypoints(self):
        from xg_platform.windows_pipe_connection import Win32PipeConnection
        for pass_connection_to_adapter in (True, False):
            with self.subTest(pass_connection_to_adapter=pass_connection_to_adapter):
                adapter, _, _, _, pipe_api, _ = self._adapter()
                handle = adapter.create_session_pipe("pipe-cross-entry-race", SERVICE_SID)
                bundle = adapter._pipe_bundles[handle]
                entered = threading.Event()
                release = threading.Event()
                native_calls = []
                def blocked_native_close(value):
                    native_calls.append(value)
                    entered.set()
                    if not release.wait(2):
                        raise RuntimeError("test close barrier timed out")
                    return True
                pipe_api.close = blocked_native_close
                class ConnectionApi:
                    def close_handle(self, value):
                        return pipe_api.close(value)
                connection = Win32PipeConnection(
                    handle, ConnectionApi(), pipe_bundle=bundle,
                    quarantine_registry=adapter._pipe_quarantine,
                )
                errors = []
                first = threading.Thread(target=lambda: self._capture_error(
                    errors, connection.close_server_handle))
                adapter_arg = connection if pass_connection_to_adapter else None
                second = threading.Thread(target=lambda: self._capture_error(
                    errors, lambda: adapter.close_pipe(handle, adapter_arg)))
                first.start()
                self.assertTrue(entered.wait(1), "connection path did not enter native close")
                second.start()
                release.set()
                first.join(2); second.join(2)
                self.assertFalse(first.is_alive())
                self.assertFalse(second.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(native_calls, [handle])
                self.assertEqual(bundle.state, "closed")
                self.assertEqual(connection.state, "closed")

    @staticmethod
    def _capture_error(errors, action):
        try:
            action()
        except BaseException as exc:
            errors.append(exc)

    def test_pipe_close_fences_new_io_while_active_operation_drains(self):
        adapter,_,_,_,pipe_api,_=self._adapter()
        handle=adapter.create_session_pipe("pipe-close-fence",SERVICE_SID)
        connection=adapter.prepare_pipe_connection(handle)
        bundle=adapter._pipe_bundles[handle]
        operation=OverlappedOperationBundle(bundle,991,object(),bytearray(b"in-flight"),"read")
        self.assertFalse(adapter.disconnect_pipe(connection))
        self.assertFalse(adapter.close_pipe(handle,connection))
        self.assertNotIn(handle,pipe_api.closed)
        with self.assertRaisesRegex(ResourceAcquisitionError,"closing"):
            OverlappedOperationBundle(bundle,992,object(),bytearray(b"late"),"write")
        # Kernel completion is not enough: the Event/resource lease must also retire.
        operation.mark_terminal("drained")
        self.assertFalse(adapter.close_pipe(handle,connection))
        self.assertNotIn(handle,pipe_api.closed)
        operation.mark_event_closed()
        operation.acquisition.release("transport")
        bundle.release_operation(operation.operation_id)
        self.assertTrue(adapter.disconnect_pipe(connection))
        self.assertTrue(adapter.close_pipe(handle,connection))
        self.assertTrue(connection.closed)
        self.assertEqual(bundle.state,"closed")

    def test_pipe_with_quarantined_overlapped_operation_cannot_be_closed(self):
        adapter,_,_,_,pipe,_=self._adapter()
        handle=adapter.create_session_pipe("pipe-name",SERVICE_SID)
        bundle=adapter._pipe_bundles[handle]
        operation=OverlappedOperationBundle(bundle,991,object(),bytearray(b"x"),"read")
        operation.quarantine("transport")
        self.assertFalse(adapter.close_pipe(handle))
        self.assertEqual(operation.acquisition.owner,"adapter")
        self.assertFalse(bundle.acquisition.released)
        self.assertNotIn(handle,pipe.closed)

    def test_process_creation_is_disabled_by_default(self):
        adapter,*_=self._adapter(allow=False)
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("a"*32,build_session_pipe_name("a"*32),4001,SERVICE_SID)
        with self.assertRaisesRegex(GatewayHostError,"disabled"):
            adapter.create_worker_suspended("echo",{},bootstrap)

    def test_maps_host_lifecycle_to_existing_primitives_and_sends_only_allowlisted_request(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        host=GatewayServiceHost(adapter,allowed_handlers={"echo":("tests.worker_handlers","return_text")})
        self.assertEqual(adapter.current_process_id()>0,True)
        self.assertEqual(adapter.resolve_service_sid(),SERVICE_SID)
        self.assertTrue(adapter.process_has_sid(4001,SERVICE_SID))
        host.establish_service_identity()
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe", return_value=SimpleNamespace(request_id="b"*32)) as handshake:
            record=host.launch_worker("echo",{"text":"adapter-test"})
        self.assertEqual(handshake.call_args.kwargs["pipe_handle"],900)
        owned_connection=handshake.call_args.kwargs["connection"]
        self.assertIsInstance(owned_connection,FakeConnection)
        self.assertEqual(owned_connection.handle,900)
        self.assertEqual(owned_connection.state,"connected")
        self.assertEqual(record.worker_pid,5001)
        self.assertEqual(calls[0][0][-2:],["echo","100000"])
        self.assertEqual(calls[0][2]["XG_GATEWAY_PID"],str(host._gateway_pid))
        self.assertEqual(calls[0][2]["XG_WORKER_PIPE_NAME"],record.pipe_name)
        self.assertEqual(bytes(process.stdin.data),b'{"arguments":{"text":"adapter-test"}}\n')
        self.assertEqual(launcher.resumed,[502])
        self.assertEqual(job.assigned,[501])
        self.assertEqual(pipe.created,[(record.pipe_name,SERVICE_SID)])
        self.assertEqual(record.state.value,"running")
        self.assertFalse(hasattr(record,"handshake_request_id"))
        self.assertFalse(hasattr(record,"pipe_connection"))
        self.assertFalse(hasattr(record,"worker"))
        self.assertFalse(hasattr(host.snapshot()[0],"pipe_connection"))
        self.assertEqual(host.complete_worker(record.request_id,timeout_seconds=5),{"status":"success","output":"adapter-result"})
        self.assertEqual(host.snapshot(),())
        self.assertTrue(process.stdin.closed)
        self.assertTrue(owned_connection.closed)
        self.assertNotIn(900,adapter._pipe_bundles)
        self.assertTrue(job.closed)
        self.assertTrue(process._handle.closed)

    def test_host_quarantines_adapter_job_close_unknown_without_second_native_close(self):
        adapter, process, launcher, job, pipe, calls = self._adapter()
        host = GatewayServiceHost(adapter, allowed_handlers={"echo": ("tests.worker_handlers", "return_text")})
        host.establish_service_identity()
        close_calls = []

        def close_then_interrupt():
            close_calls.append("native_close")
            job.closed = True
            raise KeyboardInterrupt("Job CloseHandle outcome interrupted")

        job.close_handle_confirmed = close_then_interrupt
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe",
                   return_value=SimpleNamespace(request_id="d" * 32)):
            receipt = host.launch_worker("echo", {"text": "close-unknown"})
            with self.assertRaisesRegex(KeyboardInterrupt, "outcome interrupted"):
                host.complete_worker(receipt.request_id, timeout_seconds=5)

        snapshot = host.snapshot()
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0].state.value, "quarantined")
        self.assertTrue(snapshot[0].job_handle_pending)
        self.assertFalse(snapshot[0].pipe_handle_pending)
        self.assertTrue(snapshot[0].worker_handles_closed)
        self.assertEqual(close_calls, ["native_close"])
        self.assertIn(700, adapter._job_close_unknown)

        # Adapter's unknown-outcome fence refuses to close the same numeric
        # HANDLE again; Host keeps the record rather than falsely retiring it.
        self.assertEqual(host.retry_quarantined_cleanup(), (0, 1))
        self.assertEqual(close_calls, ["native_close"])
        self.assertEqual(len(host.snapshot()), 1)
        self.assertTrue(host.snapshot()[0].job_handle_pending)
        self.assertTrue(process._handle.closed)
        self.assertNotIn(900, adapter._pipe_bundles)
        self.assertEqual(launcher.resumed, [502])
        self.assertEqual(job.assigned, [501])

    def test_host_quarantines_adapter_process_close_unknown_without_second_native_close(self):
        adapter, process, launcher, job, pipe, calls = self._adapter()
        host = GatewayServiceHost(adapter, allowed_handlers={"echo": ("tests.worker_handlers", "return_text")})
        host.establish_service_identity()

        class SideEffectThenInterrupt:
            def __init__(self):
                self.closed = False
                self.calls = 0

            def Close(self):
                self.calls += 1
                self.closed = True
                raise KeyboardInterrupt("Process CloseHandle outcome interrupted")

        process_handle = SideEffectThenInterrupt()
        process._handle = process_handle
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe",
                   return_value=SimpleNamespace(request_id="e" * 32)):
            receipt = host.launch_worker("echo", {"text": "process-close-unknown"})
            with self.assertRaisesRegex(KeyboardInterrupt, "outcome interrupted"):
                host.complete_worker(receipt.request_id, timeout_seconds=5)

        snapshot = host.snapshot()
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0].state.value, "quarantined")
        self.assertFalse(snapshot[0].pipe_handle_pending)
        self.assertFalse(snapshot[0].job_handle_pending)
        self.assertFalse(snapshot[0].worker_handles_closed)
        self.assertTrue(process_handle.closed)
        self.assertEqual(process_handle.calls, 1)
        state = adapter._process_state_by_pid(snapshot[0].worker_pid)
        self.assertTrue(state.process_handle_close_outcome_unknown)
        self.assertIn(snapshot[0].worker_pid, adapter._workers)

        # Host retry may retire no uncertain native handle: Adapter's unknown
        # fence returns False and the public record remains quarantined.
        self.assertEqual(host.retry_quarantined_cleanup(), (0, 1))
        self.assertEqual(process_handle.calls, 1)
        self.assertEqual(len(host.snapshot()), 1)
        self.assertFalse(host.snapshot()[0].worker_handles_closed)
        self.assertTrue(process.stdin.closed)
        self.assertTrue(process.stdout.closed)
        self.assertNotIn(900, adapter._pipe_bundles)
        self.assertTrue(job.closed)
        self.assertEqual(launcher.resumed, [502])
        self.assertEqual(job.assigned, [501])

    def test_authentication_is_required_before_request_is_sent(self):
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("c"*32,build_session_pipe_name("c"*32),4001,SERVICE_SID)
        worker=adapter.create_worker_suspended("echo",{"x":1},bootstrap)
        job=adapter.create_kill_on_close_job(); adapter.assign_process_to_job(job,worker.process_handle)
        pipe=adapter.create_session_pipe(bootstrap.pipe_name,SERVICE_SID)
        connection=adapter.prepare_pipe_connection(pipe)
        adapter.resume_worker(worker.thread_handle); adapter.connect_session_pipe(connection)
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe",side_effect=RuntimeError("handshake")):
            with self.assertRaisesRegex(RuntimeError,"handshake"):
                adapter.authenticate_pipe_peers(pipe,connection,bootstrap.pipe_name,worker.pid,4001,SERVICE_SID)
        self.assertEqual(bytes(process.stdin.data),b"")


    def test_request_send_close_unknown_quarantines_and_prevents_replay(self):
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("e"*32,build_session_pipe_name("e"*32),4001,SERVICE_SID)
        worker=adapter.create_worker_suspended("echo",{"x":1},bootstrap)
        job=adapter.create_kill_on_close_job(); adapter.assign_process_to_job(job,worker.process_handle)
        pipe=adapter.create_session_pipe(bootstrap.pipe_name,SERVICE_SID)
        connection=adapter.prepare_pipe_connection(pipe)
        adapter.resume_worker(worker.thread_handle); adapter.connect_session_pipe(connection)

        class SideEffectThenError(FakeStdin):
            def __init__(self): super().__init__(); self.close_calls=0
            def close(self):
                self.close_calls+=1
                self.closed=True
                raise RuntimeError("stdin close interrupted after side effect")

        stream=SideEffectThenError()
        process.stdin=stream
        session=SimpleNamespace(request_id="f"*32)
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe",return_value=session):
            with self.assertRaisesRegex(RuntimeError,"after side effect"):
                adapter.authenticate_pipe_peers(pipe,connection,bootstrap.pipe_name,worker.pid,4001,SERVICE_SID)

        state=adapter._process_state_by_pid(worker.pid)
        self.assertTrue(state.request_send_outcome_unknown)
        self.assertEqual(state.stream_close_outcome_unknown,{"stdin"})
        self.assertIs(state.pipe_session,session)
        self.assertEqual(stream.close_calls,1)
        self.assertFalse(adapter.close_worker_handles(worker))
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe") as handshake:
            with self.assertRaisesRegex(GatewayHostError,"one-time authenticated request"):
                adapter.authenticate_pipe_peers(pipe,connection,bootstrap.pipe_name,worker.pid,4001,SERVICE_SID)
            handshake.assert_not_called()
        self.assertEqual(stream.close_calls,1)
        self.assertTrue(bytes(stream.data).startswith(b'{"arguments":{"x":1}}'))

    def test_request_partial_write_failure_quarantines_and_prevents_replay(self):
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("8"*32,build_session_pipe_name("8"*32),4001,SERVICE_SID)
        worker=adapter.create_worker_suspended("echo",{"x":2},bootstrap)
        job=adapter.create_kill_on_close_job(); adapter.assign_process_to_job(job,worker.process_handle)
        pipe=adapter.create_session_pipe(bootstrap.pipe_name,SERVICE_SID)
        connection=adapter.prepare_pipe_connection(pipe)
        adapter.resume_worker(worker.thread_handle); adapter.connect_session_pipe(connection)

        class PartialWriteThenError(FakeStdin):
            def __init__(self): super().__init__(); self.write_calls=0
            def write(self,data):
                self.write_calls+=1
                self.data.extend(data[:7])
                raise RuntimeError("partial stdin write")

        stream=PartialWriteThenError()
        process.stdin=stream
        session=SimpleNamespace(request_id="h"*32)
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe",return_value=session):
            with self.assertRaisesRegex(RuntimeError,"partial stdin write"):
                adapter.authenticate_pipe_peers(pipe,connection,bootstrap.pipe_name,worker.pid,4001,SERVICE_SID)

        state=adapter._process_state_by_pid(worker.pid)
        self.assertTrue(state.request_send_outcome_unknown)
        self.assertFalse(state.request_sent)
        self.assertIs(state.pipe_session,session)
        self.assertEqual(stream.write_calls,1)
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe") as handshake:
            with self.assertRaisesRegex(GatewayHostError,"one-time authenticated request"):
                adapter.authenticate_pipe_peers(pipe,connection,bootstrap.pipe_name,worker.pid,4001,SERVICE_SID)
            handshake.assert_not_called()
        self.assertEqual(stream.write_calls,1)
        self.assertEqual(bytes(stream.data),b'{"argum')

    def test_malformed_process_factory_result_is_retained_for_retry(self):
        adapter,process,*_=self._adapter()
        process.pid=0
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("d"*32,build_session_pipe_name("d"*32),4001,SERVICE_SID)
        with self.assertRaisesRegex(GatewayHostError,"invalid native"):
            adapter.create_worker_suspended("echo",{},bootstrap)
        self.assertEqual(adapter.unresolved_resource_count(),1)
        # Unknown cleanup outcome must not silently discard the resource owner.
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)

    def test_duplicate_job_handle_is_quarantined_without_closing_existing_owner(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        handle=adapter.create_kill_on_close_job()
        with self.assertRaisesRegex(GatewayHostError,"duplicate Job Object"):
            adapter.create_kill_on_close_job()
        self.assertEqual(adapter.unresolved_resource_count(),1)
        self.assertFalse(job.closed)
        alias=adapter._unresolved[0]["resource"]
        self.assertIsInstance(alias,ResourceAcquisition)
        self.assertIs(alias.resource,job)
        self.assertEqual(alias.owner,"adapter")
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertFalse(alias.released)
        self.assertIn(handle,adapter._jobs)

    def test_returned_worker_token_transfer_keyboard_interrupt_is_quarantined(self):
        adapter,process,*_=self._adapter()
        token=ResourceAcquisition(process._native,"worker_factory")
        calls=[]
        def interrupt_transfer(expected,new):
            calls.append((expected,new))
            raise KeyboardInterrupt("worker ownership transfer interrupted")
        token.transfer=interrupt_transfer
        process._native._resource_acquisition=token
        adapter._process_factory=lambda *args,**kwargs: process
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("6"*32,build_session_pipe_name("6"*32),4001,SERVICE_SID)
        with self.assertRaisesRegex(KeyboardInterrupt,"worker ownership transfer interrupted"):
            adapter.create_worker_suspended("echo",{},bootstrap)
        self.assertEqual(calls,[("worker_factory","adapter")])
        self.assertEqual(adapter.unresolved_resource_count(),1)
        item=adapter._unresolved[0]
        self.assertTrue(item["handle_alias"])
        self.assertIs(item["resource"],process)
        self.assertIs(item["acquisition"],token)
        self.assertFalse(token.released)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertFalse(token.released)
        self.assertFalse(process._handle.closed)

    def test_factory_error_worker_token_transfer_failure_is_quarantined(self):
        adapter,process,*_=self._adapter()
        token=ResourceAcquisition(process._native,"worker_factory")
        token.transfer=lambda expected,new: (_ for _ in ()).throw(
            RuntimeError("worker factory ownership transfer failed"))
        error=SuspendedProcessAcquisitionError("partial worker",token)
        adapter._process_factory=lambda *args,**kwargs: (_ for _ in ()).throw(error)
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("7"*32,build_session_pipe_name("7"*32),4001,SERVICE_SID)
        with self.assertRaisesRegex(GatewayHostError,"quarantined"):
            adapter.create_worker_suspended("echo",{},bootstrap)
        self.assertEqual(adapter.unresolved_resource_count(),1)
        item=adapter._unresolved[0]
        self.assertTrue(item["handle_alias"])
        self.assertIs(item["resource"],token)
        self.assertIs(item["acquisition"],token)
        self.assertEqual(token.owner,"worker_factory")
        self.assertFalse(token.released)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertFalse(token.released)

    def test_partial_native_factory_result_is_adopted_and_retried_by_adapter(self):
        adapter,process,launcher,*_=self._adapter()
        partial=SimpleNamespace(process_handle=801,thread_handle=802)
        token=ResourceAcquisition(partial,"worker_factory")
        def broken_factory(*args,**kwargs):
            raise SuspendedProcessAcquisitionError("malformed CreateProcessW result",token)
        adapter._process_factory=broken_factory
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("9"*32,build_session_pipe_name("9"*32),4001,SERVICE_SID)
        with self.assertRaisesRegex(GatewayHostError,"quarantined"):
            adapter.create_worker_suspended("echo",{},bootstrap)
        self.assertEqual(token.owner,"adapter")
        self.assertEqual(adapter.unresolved_resource_count(),1)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),0)
        self.assertTrue(token.released)
        self.assertEqual((partial.process_handle,partial.thread_handle),(0,0))
        self.assertEqual(len(launcher.partial_cleanups),1)

    def test_partial_native_factory_cleanup_failure_stays_quarantined(self):
        adapter,process,launcher,*_=self._adapter()
        launcher.partial_cleanup_result=False
        token=ResourceAcquisition(SimpleNamespace(process_handle=811,thread_handle=812),"worker_factory")
        adapter._process_factory=lambda *args,**kwargs: (_ for _ in ()).throw(
            SuspendedProcessAcquisitionError("partial result",token))
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("8"*32,build_session_pipe_name("8"*32),4001,SERVICE_SID)
        with self.assertRaises(GatewayHostError):
            adapter.create_worker_suspended("echo",{},bootstrap)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertFalse(token.released)
        self.assertEqual(token.owner,"adapter")

    def test_job_factory_existing_acquisition_is_transferred_not_replaced(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        token=ResourceAcquisition(job,"job_factory")
        job._resource_acquisition=token
        handle=adapter.create_kill_on_close_job()
        self.assertIs(adapter._job_acquisitions[handle],token)
        self.assertEqual(token.owner,"adapter")
        self.assertTrue(adapter.close_job(handle))
        self.assertTrue(token.released)

    def test_job_factory_mismatched_acquisition_quarantines_both_references(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        other_job=FakeJob()
        token=ResourceAcquisition(other_job,"job_factory")
        job._resource_acquisition=token
        with self.assertRaisesRegex(GatewayHostError,"invalid acquisition token"):
            adapter.create_kill_on_close_job()
        self.assertEqual(adapter.unresolved_resource_count(),1)
        item=adapter._unresolved[0]
        self.assertIs(item["resource"],job)
        self.assertIs(item["acquisition"],token)
        self.assertIs(token.resource,other_job)
        self.assertFalse(job.closed)
        self.assertFalse(other_job.closed)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertFalse(token.released)
        self.assertFalse(job.closed)
        self.assertFalse(other_job.closed)

    def test_job_factory_released_acquisition_quarantines_job_reference(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        token=ResourceAcquisition(job,"job_factory")
        token.release("job_factory")
        job._resource_acquisition=token
        with self.assertRaisesRegex(GatewayHostError,"invalid acquisition token"):
            adapter.create_kill_on_close_job()
        self.assertEqual(adapter.unresolved_resource_count(),1)
        item=adapter._unresolved[0]
        self.assertIs(item["resource"],job)
        self.assertIs(item["acquisition"],token)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertTrue(token.released)
        self.assertFalse(job.closed)

    def test_job_factory_acquisition_transfer_failure_quarantines_resource(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        token=ResourceAcquisition(job,"job_factory")
        token.transfer=lambda expected,new: (_ for _ in ()).throw(RuntimeError("injected transfer failure"))
        job._resource_acquisition=token
        with self.assertRaisesRegex(GatewayHostError,"invalid acquisition token"):
            adapter.create_kill_on_close_job()
        self.assertEqual(adapter.unresolved_resource_count(),1)
        self.assertIs(adapter._unresolved[0]["resource"],job)
        self.assertIs(adapter._unresolved[0]["acquisition"],token)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertFalse(job.closed)
        self.assertFalse(token.released)

    def test_job_acquisition_released_only_after_confirmed_close(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        handle=adapter.create_kill_on_close_job()
        acquisition=adapter._job_acquisitions[handle]
        self.assertIs(acquisition.resource,job)
        self.assertEqual(acquisition.owner,"adapter")
        self.assertFalse(acquisition.released)
        self.assertTrue(adapter.close_job(handle))
        self.assertTrue(acquisition.released)
        self.assertNotIn(handle,adapter._job_acquisitions)

    def test_job_factory_exception_with_partial_acquisition_is_quarantined(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        partial=FakeJob()
        token=ResourceAcquisition(partial,"job_factory")
        def broken_factory():
            raise SuspendedProcessAcquisitionError("factory failed after CreateJobObject",token)
        adapter._job_factory=broken_factory
        with self.assertRaisesRegex(GatewayHostError,"quarantined"):
            adapter.create_kill_on_close_job()
        self.assertEqual(token.owner,"adapter")
        self.assertEqual(adapter.unresolved_resource_count(),1)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),0)
        self.assertTrue(token.released)
        self.assertTrue(partial.closed)

    def test_job_close_failure_keeps_acquisition_for_retry(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        handle=adapter.create_kill_on_close_job()
        acquisition=adapter._job_acquisitions[handle]
        job.close_handle_confirmed=lambda:False
        self.assertFalse(adapter.close_job(handle))
        self.assertFalse(acquisition.released)
        self.assertIn(handle,adapter._jobs)
        job.close_handle_confirmed=lambda:(setattr(job,"closed",True) or True)
        self.assertTrue(adapter.close_job(handle))
        self.assertTrue(acquisition.released)

    def test_job_token_release_precommit_failure_retries_without_reclosing_native_handle(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        handle=adapter.create_kill_on_close_job()
        acquisition=adapter._job_acquisitions[handle]
        close_calls=[]
        original_close=job.close_handle_confirmed
        def counted_close():
            close_calls.append("close")
            return original_close()
        job.close_handle_confirmed=counted_close
        original_release=acquisition.release
        release_calls=[]
        def fail_before_release(owner):
            release_calls.append(owner)
            raise RuntimeError("release failed before commit")
        acquisition.release=fail_before_release
        self.assertFalse(adapter.close_job(handle))
        self.assertEqual(close_calls,["close"])
        self.assertIn(handle,adapter._jobs)
        self.assertIn(handle,adapter._job_acquisitions)
        self.assertIn(handle,adapter._job_close_committed)
        self.assertFalse(acquisition.released)
        acquisition.release=original_release
        self.assertTrue(adapter.close_job(handle))
        self.assertEqual(close_calls,["close"])
        self.assertTrue(acquisition.released)
        self.assertNotIn(handle,adapter._jobs)
        self.assertNotIn(handle,adapter._job_acquisitions)

    def test_job_registry_retirement_recovers_after_token_release_committed_then_interrupted(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        handle=adapter.create_kill_on_close_job()
        acquisition=adapter._job_acquisitions[handle]
        close_calls=[]
        original_close=job.close_handle_confirmed
        def counted_close():
            close_calls.append("close")
            return original_close()
        job.close_handle_confirmed=counted_close
        original_release=acquisition.release
        release_calls=[]
        def release_then_interrupt(owner):
            release_calls.append(owner)
            original_release(owner)
            raise KeyboardInterrupt("after job token release commit")
        acquisition.release=release_then_interrupt
        with self.assertRaisesRegex(KeyboardInterrupt,"after job token release commit"):
            adapter.close_job(handle)
        self.assertTrue(acquisition.released)
        self.assertEqual(close_calls,["close"])
        self.assertIn(handle,adapter._jobs)
        self.assertIn(handle,adapter._job_acquisitions)
        self.assertTrue(adapter.close_job(handle))
        self.assertEqual(close_calls,["close"])
        self.assertEqual(release_calls,["adapter"])
        self.assertNotIn(handle,adapter._jobs)
        self.assertNotIn(handle,adapter._job_acquisitions)

    def test_concurrent_job_close_is_single_flight_through_token_and_registry_retirement(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        handle=adapter.create_kill_on_close_job()
        acquisition=adapter._job_acquisitions[handle]
        entered=threading.Event(); release=threading.Event(); close_calls=[]
        def blocking_close():
            close_calls.append("close")
            entered.set()
            release.wait(2)
            job.closed=True
            return True
        job.close_handle_confirmed=blocking_close
        results=[]
        first=threading.Thread(target=lambda: results.append(adapter.close_job(handle)))
        first.start()
        self.assertTrue(entered.wait(1))
        second=threading.Thread(target=lambda: results.append(adapter.close_job(handle)))
        second.start(); second.join(1)
        self.assertFalse(second.is_alive())
        self.assertEqual(results,[False])
        self.assertEqual(close_calls,["close"])
        self.assertFalse(acquisition.released)
        self.assertIn(handle,adapter._jobs)
        self.assertIn(handle,adapter._job_acquisitions)
        release.set(); first.join(1)
        self.assertFalse(first.is_alive())
        self.assertCountEqual(results,[False,True])
        self.assertEqual(close_calls,["close"])
        self.assertTrue(acquisition.released)
        self.assertNotIn(handle,adapter._jobs)
        self.assertNotIn(handle,adapter._job_acquisitions)

    def test_job_factory_partial_token_transfer_failure_is_quarantined_without_native_close(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        token=ResourceAcquisition(job,"factory")
        transfer_calls=[]
        def fail_transfer(expected,new):
            transfer_calls.append((expected,new))
            raise RuntimeError("ownership transfer rejected")
        token.transfer=fail_transfer
        class FactoryFailure(Exception):
            def __init__(self, acquisition):
                super().__init__("factory failed after allocation")
                self.acquisition=acquisition
        def factory():
            raise FactoryFailure(token)
        adapter._job_factory=factory
        with self.assertRaisesRegex(GatewayHostError,"ownership transfer failed"):
            adapter.create_kill_on_close_job()
        self.assertEqual(transfer_calls,[("factory","adapter")])
        self.assertEqual(len(adapter._unresolved),1)
        item=adapter._unresolved[0]
        self.assertEqual(item["kind"],"job_invalid_acquisition")
        self.assertTrue(item["handle_alias"])
        self.assertIs(item["resource"],token)
        self.assertIs(item["acquisition"],token)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertFalse(token.released)
        self.assertEqual(calls,[])
        self.assertFalse(job.closed)

    def test_returned_job_token_transfer_keyboard_interrupt_is_quarantined_before_propagation(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        token=ResourceAcquisition(job,"factory")
        transfer_calls=[]
        def interrupt_transfer(expected,new):
            transfer_calls.append((expected,new))
            raise KeyboardInterrupt("ownership transfer interrupted")
        token.transfer=interrupt_transfer
        job._resource_acquisition=token
        adapter._job_factory=lambda: job
        with self.assertRaises(KeyboardInterrupt):
            adapter.create_kill_on_close_job()
        self.assertEqual(transfer_calls,[("factory","adapter")])
        self.assertEqual(len(adapter._unresolved),1)
        item=adapter._unresolved[0]
        self.assertEqual(item["kind"],"job_invalid_acquisition")
        self.assertTrue(item["handle_alias"])
        self.assertIs(item["resource"],job)
        self.assertIs(item["acquisition"],token)
        self.assertFalse(token.released)
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertFalse(token.released)
        self.assertEqual(calls,[])
        self.assertFalse(job.closed)

    def test_unresolved_job_token_release_precommit_failure_retries_without_native_reclose(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        handle=adapter.create_kill_on_close_job()
        token=adapter._job_acquisitions[handle]
        adapter._jobs.pop(handle)
        adapter._job_acquisitions.pop(handle)
        close_calls=[]
        original_close=job.close_handle_confirmed
        def counted_close():
            close_calls.append("close")
            return original_close()
        job.close_handle_confirmed=counted_close
        original_release=token.release
        release_calls=[]
        def fail_before_commit(owner):
            release_calls.append(owner)
            raise RuntimeError("token release precommit failure")
        token.release=fail_before_commit
        adapter._unresolved.append({"kind":"job_acquisition","resource":token,
            "reason":"test invalid-handle recovery","handle_alias":False})
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(close_calls,["close"])
        self.assertEqual(adapter._unresolved[0]["kind"],"job_token_release_after_close")
        self.assertFalse(token.released)
        token.release=original_release
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),0)
        self.assertEqual(close_calls,["close"])
        self.assertTrue(token.released)
        self.assertEqual(release_calls,["adapter"])

    def test_unresolved_job_token_release_commit_then_interrupt_retries_token_only(self):
        adapter,process,launcher,job,pipe,calls=self._adapter()
        handle=adapter.create_kill_on_close_job()
        token=adapter._job_acquisitions[handle]
        adapter._jobs.pop(handle)
        adapter._job_acquisitions.pop(handle)
        close_calls=[]
        original_close=job.close_handle_confirmed
        def counted_close():
            close_calls.append("close")
            return original_close()
        job.close_handle_confirmed=counted_close
        original_release=token.release
        release_calls=[]
        def release_then_interrupt(owner):
            release_calls.append(owner)
            original_release(owner)
            raise KeyboardInterrupt("after token release commit")
        token.release=release_then_interrupt
        adapter._unresolved.append({"kind":"job_acquisition","resource":token,
            "reason":"test invalid-handle recovery","handle_alias":False})
        with self.assertRaisesRegex(KeyboardInterrupt,"after token release commit"):
            adapter.retry_unresolved_resource_cleanup()
        self.assertTrue(token.released)
        self.assertEqual(close_calls,["close"])
        self.assertEqual(adapter._unresolved[0]["kind"],"job_token_release_after_close")
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),0)
        self.assertEqual(close_calls,["close"])
        self.assertEqual(release_calls,["adapter"])

    def test_process_creation_gate_requires_explicit_boolean(self):
        root=Path(__file__).resolve().parents[1]
        with self.assertRaisesRegex(ValueError,"explicit boolean"):
            Win32GatewayHostAdapter(project_root=root,allow_process_creation="yes")

    def test_stdout_overflow_terminates_job_and_host_quarantines_only_if_cleanup_fails(self):
        adapter,process,launcher,job,pipe,calls=self._adapter(max_output_chars=1,stdout=io.BytesIO(b"x"*5000))
        host=GatewayServiceHost(adapter,allowed_handlers={"echo":("tests.worker_handlers","return_text")})
        host.establish_service_identity()
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe", return_value=SimpleNamespace(request_id="e"*32)):
            record=host.launch_worker("echo",{"x":1})
        with self.assertRaisesRegex(GatewayHostError,"execution failed"):
            host.complete_worker(record.request_id,timeout_seconds=5)
        self.assertEqual(job.active,0)
        self.assertEqual(host.snapshot(),())

    def test_concurrent_worker_close_is_single_flight_through_token_and_registry_retirement(self):
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("d"*32,build_session_pipe_name("d"*32),4001,SERVICE_SID)
        worker=adapter.create_worker_suspended("echo",{},bootstrap)
        token=ResourceAcquisition(process._native,"worker_factory")
        token.transfer("worker_factory","adapter")
        process._native._resource_acquisition=token
        entered=threading.Event(); release=threading.Event(); calls=[]
        class BlockingHandle:
            closed=False
            def Close(self):
                calls.append("close")
                entered.set()
                release.wait(2)
                self.closed=True
        process._handle=BlockingHandle()
        results=[]
        first=threading.Thread(target=lambda: results.append(adapter.close_worker_handles(worker)))
        first.start()
        self.assertTrue(entered.wait(1))
        second=threading.Thread(target=lambda: results.append(adapter.close_worker_handles(worker)))
        second.start(); second.join(1)
        self.assertFalse(second.is_alive())
        self.assertEqual(results,[False])
        self.assertEqual(calls,["close"])
        self.assertFalse(token.released)
        self.assertIn(worker.pid,adapter._workers)
        release.set(); first.join(1)
        self.assertFalse(first.is_alive())
        self.assertCountEqual(results,[False,True])
        self.assertTrue(token.released)
        self.assertNotIn(worker.pid,adapter._workers)
        self.assertEqual(calls,["close"])

    def test_worker_registry_retirement_recovers_after_token_release_committed_then_interrupted(self):
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("e"*32,build_session_pipe_name("e"*32),4001,SERVICE_SID)
        worker=adapter.create_worker_suspended("echo",{},bootstrap)
        token=ResourceAcquisition(process._native,"adapter")
        process._native._resource_acquisition=token
        release_calls=[]
        original_release=token.release
        def release_then_interrupt(expected):
            release_calls.append(expected)
            original_release(expected)
            raise KeyboardInterrupt("after token release commit")
        token.release=release_then_interrupt
        native_close_calls=[]
        original_close=process._handle.Close
        def counted_close():
            native_close_calls.append("process")
            original_close()
        process._handle.Close=counted_close
        with self.assertRaisesRegex(KeyboardInterrupt,"after token release commit"):
            adapter.close_worker_handles(worker)
        self.assertTrue(token.released)
        self.assertEqual(release_calls,["adapter"])
        self.assertEqual(native_close_calls,["process"])
        self.assertIn(worker.pid,adapter._workers)
        self.assertTrue(adapter.close_worker_handles(worker))
        self.assertEqual(release_calls,["adapter"])
        self.assertEqual(native_close_calls,["process"])
        self.assertNotIn(worker.pid,adapter._workers)

    def test_process_handle_close_side_effect_then_keyboard_interrupt_is_quarantined(self):
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("f"*32,build_session_pipe_name("f"*32),4001,SERVICE_SID)
        worker=adapter.create_worker_suspended("echo",{},bootstrap)
        token=ResourceAcquisition(process._native,"adapter")
        process._native._resource_acquisition=token
        class SideEffectThenInterrupt:
            def __init__(self): self.closed=False; self.calls=0
            def Close(self):
                self.calls+=1
                self.closed=True
                raise KeyboardInterrupt("after process handle close side effect")
        handle=SideEffectThenInterrupt()
        process._handle=handle
        with self.assertRaisesRegex(KeyboardInterrupt,"after process handle close side effect"):
            adapter.close_worker_handles(worker)
        state=adapter._process_state(worker)
        self.assertTrue(state.process_handle_close_outcome_unknown)
        self.assertEqual(handle.calls,1)
        self.assertFalse(token.released)
        self.assertIn(worker.pid,adapter._workers)
        self.assertFalse(adapter.close_worker_handles(worker))
        self.assertEqual(handle.calls,1)
        self.assertFalse(token.released)
        self.assertIn(worker.pid,adapter._workers)

    def test_malformed_factory_stream_close_exception_is_quarantined_without_retry(self):
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("c"*32,build_session_pipe_name("c"*32),4001,SERVICE_SID)
        first=adapter.create_worker_suspended("echo",{},bootstrap)
        calls=[]
        class SideEffectThenError:
            closed=False
            def close(self): self.closed=True; calls.append("close"); raise RuntimeError("close after side effect")
        malformed=FakeProcess(pid=first.pid); malformed._native.process_handle=601; malformed._native.thread_handle=602
        malformed.stdin=SideEffectThenError()
        token=ResourceAcquisition(malformed._native,"worker_factory")
        malformed._native._resource_acquisition=token
        adapter._process_factory=lambda *a,**k: malformed
        with self.assertRaisesRegex(GatewayHostError,"duplicate Worker PID"):
            adapter.create_worker_suspended("echo",{},bootstrap)
        self.assertEqual(calls,["close"])
        self.assertFalse(token.released)
        self.assertEqual(adapter.unresolved_resource_count(),1)
        item=adapter._unresolved[0]
        self.assertEqual(item["stream_close_unknown"],["stdin"])
        self.assertTrue(item["handle_alias"])
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(calls,["close"])
        self.assertFalse(token.released)
        self.assertIs(adapter._workers[first.pid].process,process)

    def test_malformed_factory_keyboard_interrupt_retains_partial_worker(self):
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("d"*32,build_session_pipe_name("d"*32),4001,SERVICE_SID)
        first=adapter.create_worker_suspended("echo",{},bootstrap)
        calls=[]
        class SideEffectThenInterrupt:
            closed=False
            def close(self): self.closed=True; calls.append("close"); raise KeyboardInterrupt("close interrupted")
        malformed=FakeProcess(pid=first.pid); malformed._native.process_handle=701; malformed._native.thread_handle=702
        malformed.stdout=SideEffectThenInterrupt()
        token=ResourceAcquisition(malformed._native,"worker_factory")
        malformed._native._resource_acquisition=token
        adapter._process_factory=lambda *a,**k: malformed
        with self.assertRaisesRegex(KeyboardInterrupt,"close interrupted"):
            adapter.create_worker_suspended("echo",{},bootstrap)
        self.assertEqual(calls,["close"])
        self.assertFalse(token.released)
        self.assertEqual(adapter.unresolved_resource_count(),1)
        self.assertEqual(adapter._unresolved[0]["stream_close_unknown"],["stdout"])
        self.assertEqual(adapter.retry_unresolved_resource_cleanup(),1)
        self.assertEqual(calls,["close"])
        self.assertFalse(token.released)
        self.assertIs(adapter._workers[first.pid].process,process)

    def test_stream_close_side_effect_then_runtime_error_is_quarantined_without_retry(self):
        class SideEffectThenError:
            def __init__(self): self.closed=False; self.calls=0
            def close(self): self.calls+=1; self.closed=True; raise RuntimeError("after stream close")
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("a"*32,build_session_pipe_name("a"*32),4001,SERVICE_SID)
        worker=adapter.create_worker_suspended("echo",{},bootstrap)
        stream=SideEffectThenError(); process.stdin=stream
        token=ResourceAcquisition(process._native,"worker_factory"); token.transfer("worker_factory","adapter")
        process._native._resource_acquisition=token
        self.assertFalse(adapter.close_worker_handles(worker))
        state=adapter._process_state(worker)
        self.assertEqual(state.stream_close_outcome_unknown,{"stdin"})
        self.assertEqual(stream.calls,1)
        self.assertFalse(token.released)
        self.assertIn(worker.pid,adapter._workers)
        self.assertFalse(adapter.close_worker_handles(worker))
        self.assertEqual(stream.calls,1)
        self.assertFalse(token.released)
        self.assertIn(worker.pid,adapter._workers)
        self.assertFalse(process._handle.closed)

    def test_stream_close_side_effect_then_keyboard_interrupt_is_quarantined(self):
        class SideEffectThenInterrupt:
            def __init__(self): self.closed=False; self.calls=0
            def close(self): self.calls+=1; self.closed=True; raise KeyboardInterrupt("after stream close")
        adapter,process,*_=self._adapter()
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("b"*32,build_session_pipe_name("b"*32),4001,SERVICE_SID)
        worker=adapter.create_worker_suspended("echo",{},bootstrap)
        stream=SideEffectThenInterrupt(); process.stdout=stream
        token=ResourceAcquisition(process._native,"worker_factory"); token.transfer("worker_factory","adapter")
        process._native._resource_acquisition=token
        with self.assertRaises(KeyboardInterrupt): adapter.close_worker_handles(worker)
        state=adapter._process_state(worker)
        self.assertEqual(state.stream_close_outcome_unknown,{"stdout"})
        self.assertEqual(stream.calls,1)
        self.assertFalse(token.released)
        self.assertIn(worker.pid,adapter._workers)
        self.assertFalse(adapter.close_worker_handles(worker))
        self.assertEqual(stream.calls,1)
        self.assertFalse(token.released)
        self.assertIn(worker.pid,adapter._workers)

    def test_worker_handles_are_not_closed_while_stdout_reader_is_alive(self):
        class BlockingStream:
            def __init__(self): self.started=threading.Event(); self.release=threading.Event(); self.closed=False
            def read(self,size):
                self.started.set(); self.release.wait(3); return b""
            def close(self): self.closed=True
        stream=BlockingStream()
        adapter,process,*_=self._adapter(stdout=stream)
        from xg_platform.gateway_service_host import WorkerBootstrap
        from xg_platform.windows_named_pipe import build_session_pipe_name
        bootstrap=WorkerBootstrap("f"*32,build_session_pipe_name("f"*32),4001,SERVICE_SID)
        worker=adapter.create_worker_suspended("echo",{},bootstrap)
        job=adapter.create_kill_on_close_job(); adapter.assign_process_to_job(job,worker.process_handle)
        pipe=adapter.create_session_pipe(bootstrap.pipe_name,SERVICE_SID)
        connection=adapter.prepare_pipe_connection(pipe); adapter.resume_worker(worker.thread_handle)
        adapter.connect_session_pipe(connection)
        with patch("xg_platform.windows_worker_pipe_client.authenticate_gateway_worker_on_pipe", return_value=SimpleNamespace(request_id="f"*32)):
            adapter.authenticate_pipe_peers(pipe,connection,bootstrap.pipe_name,worker.pid,4001,SERVICE_SID)
        self.assertTrue(stream.started.wait(1))
        self.assertFalse(adapter.close_worker_handles(worker))
        self.assertFalse(process._handle.closed)
        stream.release.set()
        self.assertTrue(adapter._process_state(worker).reader_done.wait(1))
        self.assertTrue(adapter.close_worker_handles(worker))
        self.assertTrue(process._handle.closed)






    def test_host_quarantines_resume_thread_handle_close_unknown_without_retry(self):
        adapter, process, launcher, job, pipe, calls = self._adapter()
        host = GatewayServiceHost(adapter, allowed_handlers={"echo": ("tests.worker_handlers", "return_text")})
        host.establish_service_identity()
        thread_close_calls = []
        original_thread_close = process.close_thread_handle

        def counted_thread_close():
            thread_close_calls.append("close")
            return original_thread_close()

        process.close_thread_handle = counted_thread_close

        def resume_then_interrupt(native):
            native.thread_handle_close_outcome_unknown = True
            raise KeyboardInterrupt("ResumeThread committed; thread HANDLE close outcome unknown")

        launcher.resume = resume_then_interrupt
        with self.assertRaisesRegex(KeyboardInterrupt, "close outcome unknown"):
            host.launch_worker("echo", {"text": "thread-handle-unknown"})

        snapshot = host.snapshot()
        self.assertEqual(len(snapshot), 1)
        self.assertEqual(snapshot[0].state.value, "quarantined")
        self.assertFalse(snapshot[0].worker_handles_closed)
        self.assertFalse(snapshot[0].pipe_handle_pending)
        self.assertFalse(snapshot[0].job_handle_pending)
        self.assertTrue(process._handle.closed is False)
        self.assertEqual(thread_close_calls, [])
        state = adapter._process_state_by_pid(snapshot[0].worker_pid)
        self.assertTrue(state.process._native.thread_handle_close_outcome_unknown)
        self.assertIn(snapshot[0].worker_pid, adapter._workers)

        self.assertEqual(host.retry_quarantined_cleanup(), (0, 1))
        self.assertEqual(thread_close_calls, [])
        self.assertEqual(len(host.snapshot()), 1)
        self.assertFalse(host.snapshot()[0].worker_handles_closed)
        self.assertTrue(job.closed)





    def test_host_resume_call_outcome_unknown_never_retries_resume(self):
        adapter, process, launcher, job, pipe, calls = self._adapter()
        host = GatewayServiceHost(adapter, allowed_handlers={"echo": ("tests.worker_handlers", "return_text")})
        host.establish_service_identity()
        initial_thread_handle = process._native.thread_handle
        resume_calls = []

        def resume_then_interrupt(native):
            resume_calls.append(native.thread_handle)
            native.resume_outcome_unknown = True
            raise KeyboardInterrupt("ResumeThread call outcome unknown")

        launcher.resume = resume_then_interrupt
        with self.assertRaisesRegex(KeyboardInterrupt, "call outcome unknown"):
            host.launch_worker("echo", {"text": "resume-outcome-unknown"})

        self.assertEqual(resume_calls, [initial_thread_handle])
        snapshot = host.snapshot()
        self.assertEqual(snapshot, ())
        self.assertTrue(job.closed)
        self.assertEqual(resume_calls, [initial_thread_handle])
        self.assertEqual(host.retry_quarantined_cleanup(), (0, 0))
        self.assertEqual(resume_calls, [initial_thread_handle])
        self.assertEqual(host.snapshot(), ())

if __name__ == "__main__": unittest.main()
