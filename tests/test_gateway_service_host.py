import threading
import unittest
import xg_platform.gateway_service_host as gateway_service_host_module
from xg_platform.gateway_service_host import (
    GatewayServiceHost, GatewayHostError, SuspendedWorker, WorkerLifecycle, WorkerBootstrap,
    WorkerLaunchResult, GuardianSnapshot,
)
from xg_platform.windows_service_identity import SERVICE_ACCOUNT

SERVICE_SID = "S-1-5-80-111-222-333-444-555"


class FakePipeConnection:
    def __init__(self, handle):
        self.handle=handle; self.state="created"


class FakeHostApi:
    def __init__(self, fail_at=None, cleanup_ok=True):
        self.calls=[]; self.fail_at=fail_at; self.cleanup_ok=cleanup_ok
        self.gateway_pid=4000; self.worker=SuspendedWorker(5000,50,51)
        self.bootstrap=None; self.pipe_name=None; self.connection=None
    def _call(self,name):
        self.calls.append(name)
        if self.fail_at == name: raise OSError("injected " + name)
    def current_process_id(self): self._call("current_pid"); return self.gateway_pid
    def resolve_service_sid(self): self._call("resolve_sid"); return SERVICE_SID
    def process_has_sid(self,pid,sid): self._call("check_service_token"); return pid==self.gateway_pid and sid==SERVICE_SID
    def create_worker_suspended(self,handler_id,arguments,bootstrap):
        self._call("create_suspended"); self.bootstrap=bootstrap; return self.worker
    def verify_worker_suspended(self,worker): self._call("verify_suspended"); return True
    def create_kill_on_close_job(self): self._call("create_job"); return 60
    def assign_process_to_job(self,job,process): self._call("assign_job")
    def create_session_pipe(self,pipe_name,sid):
        self._call("create_pipe"); self.pipe_name=pipe_name; return 70
    def prepare_pipe_connection(self,pipe):
        self._call("prepare_connection"); self.connection=FakePipeConnection(pipe); return self.connection
    def resume_worker(self,thread): self._call("resume")
    def connect_session_pipe(self,connection):
        self._call("connect_pipe"); connection.state="connected"
    def authenticate_pipe_peers(self,pipe,connection,pipe_name,worker_pid,gateway_pid,sid):
        self._call("authenticate_peers")
        if connection is not self.connection or connection.state != "connected": raise OSError("connection mismatch")
        if (worker_pid,gateway_pid,sid)!=(5000,4000,SERVICE_SID): raise OSError("peer mismatch")
        if pipe_name != self.pipe_name: raise OSError("pipe name mismatch")
        return "a" * 32
    def terminate_worker(self,worker): self._call("terminate_worker"); return self.cleanup_ok
    def query_job_active_processes(self,job): self._call("query_job"); return 0
    def disconnect_pipe(self,connection):
        self._call("disconnect_pipe")
        if connection is None: return True
        if not self.cleanup_ok: return False
        if connection.state in {"created","connected"}: connection.state="disconnected"
        return True
    def close_pipe(self,pipe,connection=None): self._call("close_pipe"); return self.cleanup_ok
    def close_job(self,job): self._call("close_job"); return self.cleanup_ok
    def close_worker_handles(self,worker): self._call("close_worker_handles"); return self.cleanup_ok
    def wait_worker_result(self,worker,timeout_seconds):
        self._call("wait_worker_result")
        return {"status":"success","output":"done"}


class GatewayServiceHostTests(unittest.TestCase):
    def _host(self,api):
        host=GatewayServiceHost(api,allowed_handlers={"echo":("tests.worker_handlers","return_text")})
        host.establish_service_identity()
        return host
    def test_service_identity_is_mandatory(self):
        api=FakeHostApi(); api.process_has_sid=lambda *_:False
        host=GatewayServiceHost(api,allowed_handlers={"echo":("tests.worker_handlers","return_text")})
        with self.assertRaises(GatewayHostError): host.establish_service_identity()
        with self.assertRaises(GatewayHostError): host.launch_worker("echo",{})
    def test_unknown_handler_rejected_before_process_creation(self):
        api=FakeHostApi(); host=self._host(api)
        with self.assertRaises(GatewayHostError): host.launch_worker("user.module:function",{})
        self.assertNotIn("create_suspended",api.calls)
    def test_worker_is_contained_and_pipe_created_before_resume(self):
        api=FakeHostApi(); host=self._host(api)
        record=host.launch_worker("echo",{"x":1})
        self.assertIsInstance(record, WorkerLaunchResult)
        self.assertEqual(record.state,WorkerLifecycle.RUNNING)
        self.assertLess(api.calls.index("create_suspended"),api.calls.index("verify_suspended"))
        self.assertLess(api.calls.index("verify_suspended"),api.calls.index("create_job"))
        self.assertLess(api.calls.index("create_job"),api.calls.index("assign_job"))
        self.assertLess(api.calls.index("assign_job"),api.calls.index("create_pipe"))
        self.assertLess(api.calls.index("create_pipe"),api.calls.index("prepare_connection"))
        self.assertLess(api.calls.index("prepare_connection"),api.calls.index("resume"))
        self.assertLess(api.calls.index("resume"),api.calls.index("connect_pipe"))
        self.assertLess(api.calls.index("connect_pipe"),api.calls.index("authenticate_peers"))
    def test_launch_result_is_immutable_and_contains_no_guardian_resources(self):
        from dataclasses import FrozenInstanceError
        api=FakeHostApi(); host=self._host(api)
        result=host.launch_worker("echo",{})
        self.assertIsInstance(result, WorkerLaunchResult)
        self.assertEqual(result.worker_pid, api.worker.pid)
        for name in ("worker", "process_handle", "thread_handle", "job_handle",
                     "pipe_handle", "pipe_connection", "handshake_request_id"):
            self.assertFalse(hasattr(result, name), name)
        with self.assertRaises(FrozenInstanceError):
            result.state = WorkerLifecycle.CLOSED
        self.assertEqual(host.snapshot()[0].state, WorkerLifecycle.RUNNING)
        self.assertTrue(host.snapshot()[0].pipe_handle_pending)
        self.assertTrue(host.snapshot()[0].job_handle_pending)
        self.assertEqual(host.complete_worker(result.request_id, timeout_seconds=5)["status"], "success")
        self.assertEqual(host.snapshot(), ())

    def test_bootstrap_is_bound_to_single_pipe_and_gateway_identity(self):
        api=FakeHostApi(); host=self._host(api)
        record=host.launch_worker("echo",{"hello":"world"})
        self.assertIsInstance(api.bootstrap,WorkerBootstrap)
        self.assertEqual(api.bootstrap.request_id,record.request_id)
        self.assertEqual(api.bootstrap.pipe_name,record.pipe_name)
        self.assertEqual(api.bootstrap.gateway_pid,api.gateway_pid)
        self.assertEqual(api.bootstrap.service_sid,SERVICE_SID)
        self.assertEqual(dict(api.bootstrap.environment), {
            "XG_WORKER_PIPE_NAME": record.pipe_name,
            "XG_GATEWAY_PID": str(api.gateway_pid),
        })
        self.assertEqual(api.pipe_name,record.pipe_name)
        self.assertTrue(record.pipe_name.endswith(record.request_id))
        self.assertEqual(record.state,WorkerLifecycle.RUNNING)

    def test_worker_bootstrap_rejects_pipe_name_not_bound_to_request(self):
        from xg_platform.gateway_service_host import WorkerBootstrap
        with self.assertRaises(GatewayHostError):
            WorkerBootstrap("a" * 32, r"\\.\pipe\XGPlatformGateway." + "b" * 32,
                            4000, SERVICE_SID)

    def test_invalid_handshake_request_id_is_fail_closed(self):
        api=FakeHostApi()
        api.authenticate_pipe_peers=lambda *args: "invalid"
        host=self._host(api)
        with self.assertRaises(GatewayHostError):
            host.launch_worker("echo",{})
        self.assertEqual(host.snapshot(),())

    def test_assignment_failure_never_resumes_worker(self):
        api=FakeHostApi(fail_at="assign_job"); host=self._host(api)
        with self.assertRaises(GatewayHostError): host.launch_worker("echo",{})
        self.assertNotIn("resume",api.calls)
        self.assertIn("terminate_worker",api.calls)
    def test_peer_auth_failure_quarantines_if_cleanup_unconfirmed(self):
        api=FakeHostApi(fail_at="authenticate_peers",cleanup_ok=False); host=self._host(api)
        with self.assertRaises(GatewayHostError) as caught: host.launch_worker("echo",{})
        self.assertIn("quarantined",str(caught.exception))
        self.assertEqual(host.snapshot()[0].state,WorkerLifecycle.QUARANTINED)
    def test_baseexception_during_launch_runs_cleanup_before_propagation(self):
        api=FakeHostApi(); host=self._host(api)
        def interrupt(*args):
            raise KeyboardInterrupt("interrupted after Worker resumed")
        api.authenticate_pipe_peers=interrupt
        with self.assertRaisesRegex(KeyboardInterrupt,"Worker resumed"):
            host.launch_worker("echo",{})
        self.assertIn("terminate_worker",api.calls)
        self.assertIn("query_job",api.calls)
        self.assertIn("disconnect_pipe",api.calls)
        self.assertIn("close_pipe",api.calls)
        self.assertIn("close_job",api.calls)
        self.assertIn("close_worker_handles",api.calls)
        self.assertEqual(host.snapshot(),())

    def test_baseexception_during_launch_cleanup_quarantines_before_propagation(self):
        api=FakeHostApi(); host=self._host(api)
        original_disconnect=api.disconnect_pipe
        def interrupt(*args):
            raise KeyboardInterrupt("launch interrupted")
        def disconnect_after_side_effect(connection):
            connection.state="disconnected"
            raise KeyboardInterrupt("disconnect outcome interrupted")
        api.authenticate_pipe_peers=interrupt
        api.disconnect_pipe=disconnect_after_side_effect
        with self.assertRaisesRegex(KeyboardInterrupt,"launch interrupted"):
            host.launch_worker("echo",{})
        records=host.snapshot()
        self.assertEqual(len(records),1)
        self.assertEqual(records[0].state,WorkerLifecycle.QUARANTINED)
        self.assertTrue(records[0].pipe_handle_pending)
        self.assertFalse(records[0].pipe_disconnected)
        self.assertTrue(records[0].termination_confirmed)
        self.assertTrue(records[0].worker_handles_closed)
        self.assertIn("close_job",api.calls)
        self.assertIn("close_worker_handles",api.calls)
        api.disconnect_pipe=original_disconnect
        self.assertEqual(host.retry_quarantined_cleanup(),(1,0))
        self.assertEqual(host.snapshot(),())

    def test_peer_auth_failure_cleans_all_resources_when_confirmed(self):
        api=FakeHostApi(fail_at="authenticate_peers"); host=self._host(api)
        with self.assertRaises(GatewayHostError): host.launch_worker("echo",{})
        self.assertIn("close_job",api.calls)
        self.assertIn("close_pipe",api.calls)
        self.assertIn("close_worker_handles",api.calls)
        self.assertEqual(host.snapshot(),())
    def test_quarantined_cleanup_can_be_retried_without_relaunch(self):
        api=FakeHostApi(fail_at="authenticate_peers",cleanup_ok=False); host=self._host(api)
        with self.assertRaises(GatewayHostError): host.launch_worker("echo",{})
        self.assertEqual(host.snapshot()[0].state,WorkerLifecycle.QUARANTINED)
        self.assertEqual(host.snapshot()[0].pipe_name,api.bootstrap.pipe_name)
        api.fail_at=None; api.cleanup_ok=True
        recovered,remaining=host.retry_quarantined_cleanup()
        self.assertEqual((recovered,remaining),(1,0))
        self.assertEqual(len([c for c in api.calls if c=="create_suspended"]),1)

    def test_retry_only_closes_resources_not_confirmed_closed(self):
        class PartialCleanupApi(FakeHostApi):
            def __init__(self):
                super().__init__(fail_at="authenticate_peers")
                self.pipe_close_calls=0
                self.job_close_calls=0
                self.worker_close_calls=0
            def close_pipe(self,pipe,connection=None):
                self.pipe_close_calls += 1
                self._call("close_pipe")
                return self.pipe_close_calls > 1
            def close_job(self,job):
                self.job_close_calls += 1
                self._call("close_job")
                return True
            def close_worker_handles(self,worker):
                self.worker_close_calls += 1
                self._call("close_worker_handles")
                return True

        api=PartialCleanupApi(); host=self._host(api)
        with self.assertRaises(GatewayHostError):
            host.launch_worker("echo",{})
        record=host.snapshot()[0]
        self.assertTrue(record.termination_confirmed)
        self.assertTrue(record.pipe_handle_pending)
        self.assertFalse(record.job_handle_pending)
        self.assertTrue(record.worker_handles_closed)
        self.assertEqual((api.pipe_close_calls,api.job_close_calls,api.worker_close_calls),(1,1,1))
        self.assertEqual(host.retry_quarantined_cleanup(),(1,0))
        self.assertEqual((api.pipe_close_calls,api.job_close_calls,api.worker_close_calls),(2,1,1))

    def test_snapshot_is_immutable_and_exposes_no_guardian_resources(self):
        from dataclasses import FrozenInstanceError
        api=FakeHostApi(fail_at="authenticate_peers",cleanup_ok=False); host=self._host(api)
        with self.assertRaises(GatewayHostError):
            host.launch_worker("echo",{})
        snapshot=host.snapshot()[0]
        self.assertIsInstance(snapshot, GuardianSnapshot)
        self.assertTrue(snapshot.pipe_handle_pending)
        self.assertTrue(snapshot.job_handle_pending)
        for name in ("worker", "process_handle", "thread_handle", "job_handle",
                     "pipe_handle", "pipe_connection"):
            self.assertFalse(hasattr(snapshot, name), name)
        with self.assertRaises(FrozenInstanceError):
            snapshot.pipe_handle_pending = False
        self.assertTrue(host.snapshot()[0].pipe_handle_pending)
        self.assertEqual(host.retry_quarantined_cleanup(), (0, 1))
        self.assertTrue(host.snapshot()[0].pipe_handle_pending)

    def test_concurrent_cleanup_passes_are_serialized(self):
        class BlockingPipeApi(FakeHostApi):
            def __init__(self):
                super().__init__(fail_at="authenticate_peers",cleanup_ok=False)
                self.entered=threading.Event()
                self.release=threading.Event()
                self.block=False
            def close_pipe(self,pipe,connection=None):
                if self.block:
                    self.entered.set()
                    self.release.wait(2)
                    self.calls.append("close_pipe")
                    return True
                self.calls.append("close_pipe")
                return False

        api=BlockingPipeApi(); host=self._host(api)
        with self.assertRaises(GatewayHostError):
            host.launch_worker("echo",{})
        api.fail_at=None; api.cleanup_ok=True; api.block=True; api.entered.clear()
        results=[]
        worker=threading.Thread(target=lambda: results.append(host.retry_quarantined_cleanup()))
        worker.start()
        self.assertTrue(api.entered.wait(1))
        self.assertEqual(host.retry_quarantined_cleanup(),(0,1))
        api.release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(results,[(1,0)])
        self.assertEqual(api.calls.count("disconnect_pipe"),2)  # disconnect is retried before handle close\n        self.assertEqual(api.calls.count("close_pipe"),1)

    def test_quarantine_is_recorded_even_if_job_creation_fails_and_termination_is_unknown(self):
        api=FakeHostApi(fail_at="create_job",cleanup_ok=False); host=self._host(api)
        with self.assertRaises(GatewayHostError) as caught: host.launch_worker("echo",{})
        self.assertIn("quarantined",str(caught.exception))
        self.assertFalse(host.snapshot()[0].job_handle_pending)
        api.fail_at=None; api.cleanup_ok=True
        self.assertEqual(host.retry_quarantined_cleanup(),(1,0))

    def test_unconfirmed_suspended_state_never_creates_job_or_resumes(self):
        api=FakeHostApi(); api.verify_worker_suspended=lambda worker:False
        host=self._host(api)
        with self.assertRaises(GatewayHostError): host.launch_worker("echo",{})
        self.assertNotIn("create_job",api.calls)
        self.assertNotIn("resume",api.calls)

    def test_identity_cannot_be_replaced_mid_lifetime(self):
        api=FakeHostApi(); host=self._host(api)
        api.gateway_pid=4001
        with self.assertRaises(GatewayHostError): host.establish_service_identity()
    def test_arguments_must_be_json_object_shape(self):
        api=FakeHostApi(); host=self._host(api)
        with self.assertRaises(GatewayHostError): host.launch_worker("echo",[])
        self.assertNotIn("create_suspended",api.calls)


    def test_retry_cleanup_interrupt_during_pipe_disconnect_preserves_record_and_continues(self):
        api=FakeHostApi(fail_at="authenticate_peers",cleanup_ok=False)
        host=self._host(api)
        with self.assertRaises(GatewayHostError):
            host.launch_worker("echo",{})
        api.fail_at=None; api.cleanup_ok=True
        original_disconnect=api.disconnect_pipe
        def interrupt_after_disconnect(connection):
            connection.state="disconnected"
            raise KeyboardInterrupt("maintenance disconnect interrupted")
        api.disconnect_pipe=interrupt_after_disconnect
        with self.assertRaisesRegex(KeyboardInterrupt,"maintenance disconnect"):
            host.retry_quarantined_cleanup()
        record=host.snapshot()[0]
        self.assertEqual(record.state,WorkerLifecycle.QUARANTINED)
        self.assertTrue(record.pipe_handle_pending)
        self.assertFalse(record.pipe_disconnected)
        self.assertFalse(record.job_handle_pending)
        self.assertTrue(record.worker_handles_closed)
        self.assertIn("close_job",api.calls)
        self.assertIn("close_worker_handles",api.calls)
        job_close_calls=api.calls.count("close_job")
        worker_close_calls=api.calls.count("close_worker_handles")
        api.disconnect_pipe=original_disconnect
        self.assertEqual(host.retry_quarantined_cleanup(),(1,0))
        self.assertEqual(api.calls.count("close_job"),job_close_calls)
        self.assertEqual(api.calls.count("close_worker_handles"),worker_close_calls)

    def test_retry_cleanup_interrupt_during_job_close_continues_worker_close(self):
        api=FakeHostApi(fail_at="authenticate_peers",cleanup_ok=False)
        host=self._host(api)
        with self.assertRaises(GatewayHostError):
            host.launch_worker("echo",{})
        api.fail_at=None; api.cleanup_ok=True
        original_close_job=api.close_job
        def interrupt_after_job_close(job):
            api.calls.append("close_job")
            raise KeyboardInterrupt("maintenance Job close interrupted")
        api.close_job=interrupt_after_job_close
        with self.assertRaisesRegex(KeyboardInterrupt,"Job close interrupted"):
            host.retry_quarantined_cleanup()
        record=host.snapshot()[0]
        self.assertFalse(record.pipe_handle_pending)
        self.assertTrue(record.job_handle_pending)
        self.assertTrue(record.worker_handles_closed)
        self.assertIn("close_worker_handles",api.calls)
        worker_close_calls=api.calls.count("close_worker_handles")
        api.close_job=original_close_job
        self.assertEqual(host.retry_quarantined_cleanup(),(1,0))
        self.assertEqual(api.calls.count("close_worker_handles"),worker_close_calls)
        self.assertEqual(api.calls.count("close_pipe"),1)

    def test_complete_worker_wait_interruption_quarantines_before_propagation(self):
        api=FakeHostApi(); host=self._host(api)
        record=host.launch_worker("echo",{})
        original_wait=api.wait_worker_result
        def interrupt_wait(worker,timeout):
            api.calls.append("wait_worker_result")
            raise KeyboardInterrupt("result wait interrupted")
        api.wait_worker_result=interrupt_wait
        with self.assertRaisesRegex(KeyboardInterrupt,"result wait interrupted"):
            host.complete_worker(record.request_id,timeout_seconds=5)
        saved=host.snapshot()[0]
        self.assertEqual(saved.state,WorkerLifecycle.QUARANTINED)
        self.assertFalse(saved.termination_confirmed)
        self.assertIn("interrupted",saved.reason)
        self.assertNotIn("query_job",api.calls)
        self.assertNotIn("close_pipe",api.calls)
        wait_calls=api.calls.count("wait_worker_result")
        api.wait_worker_result=original_wait
        self.assertEqual(host.retry_quarantined_cleanup(),(1,0))
        self.assertEqual(api.calls.count("wait_worker_result"),wait_calls)
        self.assertEqual(host.snapshot(),())

    def test_complete_worker_job_query_interruption_quarantines_before_propagation(self):
        api=FakeHostApi(); host=self._host(api)
        record=host.launch_worker("echo",{})
        original_query=api.query_job_active_processes
        def interrupt_query(job):
            api.calls.append("query_job")
            raise KeyboardInterrupt("active process query interrupted")
        api.query_job_active_processes=interrupt_query
        with self.assertRaisesRegex(KeyboardInterrupt,"active process query interrupted"):
            host.complete_worker(record.request_id,timeout_seconds=5)
        saved=host.snapshot()[0]
        self.assertEqual(saved.state,WorkerLifecycle.QUARANTINED)
        self.assertFalse(saved.termination_confirmed)
        self.assertEqual(saved.reason,"Worker completion interrupted; cleanup pending")
        self.assertNotIn("close_pipe",api.calls)
        wait_calls=api.calls.count("wait_worker_result")
        api.query_job_active_processes=original_query
        self.assertEqual(host.retry_quarantined_cleanup(),(1,0))
        self.assertEqual(api.calls.count("wait_worker_result"),wait_calls)
        self.assertEqual(host.snapshot(),())

    def test_complete_worker_waits_then_releases_all_guardian_resources(self):
        api=FakeHostApi(); host=self._host(api)
        record=host.launch_worker("echo",{})
        result=host.complete_worker(record.request_id,timeout_seconds=5)
        self.assertEqual(result,{"status":"success","output":"done"})
        self.assertEqual(host.snapshot(),())
        self.assertLess(api.calls.index("wait_worker_result"),api.calls.index("query_job"))
        self.assertLess(api.calls.index("query_job"),api.calls.index("disconnect_pipe"))
        self.assertLess(api.calls.index("disconnect_pipe"),api.calls.index("close_pipe"))
        self.assertLess(api.calls.index("close_pipe"),api.calls.index("close_job"))
        self.assertLess(api.calls.index("close_job"),api.calls.index("close_worker_handles"))

    def test_completed_worker_cleanup_failure_stays_quarantined_and_retries(self):
        api=FakeHostApi(cleanup_ok=False); host=self._host(api)
        record=host.launch_worker("echo",{})
        with self.assertRaisesRegex(GatewayHostError,"quarantined"):
            host.complete_worker(record.request_id,timeout_seconds=5)
        pending=host.snapshot()[0]
        self.assertEqual(pending.state,WorkerLifecycle.QUARANTINED)
        self.assertTrue(pending.termination_confirmed)
        api.cleanup_ok=True
        self.assertEqual(host.retry_quarantined_cleanup(),(1,0))
        self.assertEqual(host.snapshot(),())

    def test_worker_timeout_is_terminated_and_cleanup_confirmed(self):
        api=FakeHostApi(); api.wait_worker_result=lambda worker,timeout: (_ for _ in ()).throw(TimeoutError("deadline"))
        host=self._host(api); record=host.launch_worker("echo",{})
        with self.assertRaisesRegex(GatewayHostError,"execution failed"):
            host.complete_worker(record.request_id,timeout_seconds=1)
        self.assertEqual(host.snapshot(),())
        self.assertIn("query_job",api.calls)

    def test_pipe_connection_failure_is_quarantined_and_retried_without_relaunch(self):
        api=FakeHostApi(fail_at="connect_pipe",cleanup_ok=False)
        host=self._host(api)
        with self.assertRaisesRegex(GatewayHostError,"quarantined"):
            host.launch_worker("echo",{})
        record=host.snapshot()[0]
        self.assertEqual(record.state,WorkerLifecycle.QUARANTINED)
        self.assertTrue(record.pipe_handle_pending)
        self.assertFalse(hasattr(record, "pipe_connection"))
        self.assertEqual(api.connection.state,"created")
        api.fail_at=None; api.cleanup_ok=True
        self.assertEqual(host.retry_quarantined_cleanup(),(1,0))
        self.assertEqual(api.connection.state,"disconnected")
        self.assertEqual(api.calls.count("create_suspended"),1)

    def test_resume_failure_never_starts_pipe_connection(self):
        api=FakeHostApi(fail_at="resume")
        host=self._host(api)
        with self.assertRaises(GatewayHostError): host.launch_worker("echo",{})
        self.assertNotIn("connect_pipe",api.calls)
        self.assertIn("prepare_connection",api.calls)

    def test_shutdown_interrupt_keeps_host_closed_and_quarantine_retryable(self):
        api=FakeHostApi(cleanup_ok=False)
        host=self._host(api)
        host.launch_worker("echo",{})
        api.cleanup_ok=True
        original_disconnect=api.disconnect_pipe
        def interrupt_disconnect(connection):
            raise KeyboardInterrupt("shutdown cleanup interrupted")
        api.disconnect_pipe=interrupt_disconnect
        with self.assertRaisesRegex(KeyboardInterrupt,"shutdown cleanup"):
            host.shutdown()
        self.assertEqual(host.snapshot()[0].state,WorkerLifecycle.QUARANTINED)
        with self.assertRaisesRegex(GatewayHostError,"shutting down"):
            host.launch_worker("echo",{})
        api.disconnect_pipe=original_disconnect
        self.assertEqual(host.shutdown(),(1,0))
        self.assertEqual(host.snapshot(),())

    def test_shutdown_terminates_running_worker_and_releases_resources_in_order(self):
        api=FakeHostApi(); host=self._host(api)
        host.launch_worker("echo",{})
        self.assertEqual(host.shutdown(),(1,0))
        self.assertEqual(host.snapshot(),())
        self.assertLess(api.calls.index("terminate_worker"),api.calls.index("query_job"))
        self.assertLess(api.calls.index("query_job"),api.calls.index("disconnect_pipe"))
        self.assertLess(api.calls.index("disconnect_pipe"),api.calls.index("close_pipe"))
        self.assertLess(api.calls.index("close_pipe"),api.calls.index("close_job"))
        self.assertLess(api.calls.index("close_job"),api.calls.index("close_worker_handles"))

    def test_shutdown_is_idempotent_and_does_not_repeat_native_cleanup(self):
        api=FakeHostApi(); host=self._host(api)
        host.launch_worker("echo",{})
        self.assertEqual(host.shutdown(),(1,0))
        call_counts={name:api.calls.count(name) for name in ("terminate_worker","close_pipe","close_job","close_worker_handles")}
        self.assertEqual(host.shutdown(),(0,0))
        self.assertEqual({name:api.calls.count(name) for name in call_counts},call_counts)

    def test_shutdown_rejects_new_worker_launches(self):
        api=FakeHostApi(); host=self._host(api)
        self.assertEqual(host.shutdown(),(0,0))
        with self.assertRaisesRegex(GatewayHostError,"shutting down"):
            host.launch_worker("echo",{})
        self.assertNotIn("create_suspended",api.calls)

    def test_shutdown_waits_for_inflight_launch_before_taking_cleanup_snapshot(self):
        class BlockingLaunchApi(FakeHostApi):
            def __init__(self):
                super().__init__()
                self.launch_entered=threading.Event()
                self.launch_release=threading.Event()
            def create_worker_suspended(self,handler_id,arguments,bootstrap):
                worker=super().create_worker_suspended(handler_id,arguments,bootstrap)
                self.launch_entered.set()
                self.launch_release.wait(2)
                return worker

        api=BlockingLaunchApi(); host=self._host(api)
        launched=[]; shutdown_results=[]; shutdown_done=threading.Event()
        launch_thread=threading.Thread(target=lambda: launched.append(host.launch_worker("echo",{})))
        launch_thread.start()
        self.assertTrue(api.launch_entered.wait(1))
        shutdown_thread=threading.Thread(target=lambda: (shutdown_results.append(host.shutdown()),shutdown_done.set()))
        shutdown_thread.start()
        self.assertFalse(shutdown_done.wait(0.05))
        api.launch_release.set()
        launch_thread.join(2); shutdown_thread.join(2)
        self.assertFalse(launch_thread.is_alive())
        self.assertFalse(shutdown_thread.is_alive())
        self.assertEqual(len(launched),1)
        self.assertEqual(shutdown_results,[(1,0)])
        self.assertEqual(host.snapshot(),())

    def test_shutdown_retains_failed_cleanup_and_retries_without_relaunch(self):
        api=FakeHostApi(cleanup_ok=False); host=self._host(api)
        host.launch_worker("echo",{})
        self.assertEqual(host.shutdown(),(0,1))
        self.assertEqual(host.snapshot()[0].state,WorkerLifecycle.QUARANTINED)
        api.cleanup_ok=True
        self.assertEqual(host.shutdown(),(1,0))
        self.assertEqual(host.snapshot(),())
        self.assertEqual(api.calls.count("create_suspended"),1)


    def test_shutdown_waits_for_inflight_worker_completion_without_double_cleanup(self):
        class BlockingCompletionApi(FakeHostApi):
            def __init__(self):
                super().__init__()
                self.wait_entered = threading.Event()
                self.wait_release = threading.Event()
            def wait_worker_result(self, worker, timeout_seconds):
                self._call("wait_worker_result")
                self.wait_entered.set()
                if not self.wait_release.wait(2):
                    raise TimeoutError("test did not release Worker completion")
                return {"status": "success", "output": "done"}

        api = BlockingCompletionApi()
        host = self._host(api)
        record = host.launch_worker("echo", {})
        completion_results = []
        completion_errors = []
        shutdown_results = []
        shutdown_errors = []
        shutdown_done = threading.Event()

        def complete():
            try:
                completion_results.append(host.complete_worker(record.request_id, timeout_seconds=5))
            except BaseException as exc:
                completion_errors.append(exc)

        def shutdown():
            try:
                shutdown_results.append(host.shutdown())
            except BaseException as exc:
                shutdown_errors.append(exc)
            finally:
                shutdown_done.set()

        completion_thread = threading.Thread(target=complete)
        completion_thread.start()
        self.assertTrue(api.wait_entered.wait(1))
        shutdown_thread = threading.Thread(target=shutdown)
        shutdown_thread.start()

        # shutdown must wait on the same lifecycle lock while completion owns it.
        self.assertFalse(shutdown_done.wait(0.05))
        self.assertEqual(host.snapshot()[0].state, WorkerLifecycle.COMPLETING)
        api.wait_release.set()
        completion_thread.join(2)
        shutdown_thread.join(2)

        self.assertFalse(completion_thread.is_alive())
        self.assertFalse(shutdown_thread.is_alive())
        self.assertEqual(completion_errors, [])
        self.assertEqual(shutdown_errors, [])
        self.assertEqual(completion_results, [{"status": "success", "output": "done"}])
        self.assertEqual(shutdown_results, [(0, 0)])
        self.assertEqual(host.snapshot(), ())
        self.assertEqual(api.calls.count("terminate_worker"), 0)
        for name in ("disconnect_pipe", "close_pipe", "close_job", "close_worker_handles"):
            self.assertEqual(api.calls.count(name), 1, name)


    def test_public_retry_cannot_race_completion_quarantine_commit(self):
        api = FakeHostApi()
        host = self._host(api)
        record = host.launch_worker("echo", {})
        original_retry = host.retry_quarantined_cleanup
        completion_at_retry = threading.Event()
        release_completion = threading.Event()
        completion_results = []
        completion_errors = []

        def gate_completion_retry():
            if threading.current_thread().name == "completion-owner":
                completion_at_retry.set()
                if not release_completion.wait(2):
                    raise TimeoutError("test did not release completion retry")
            return original_retry()

        host.retry_quarantined_cleanup = gate_completion_retry

        def complete():
            try:
                completion_results.append(host.complete_worker(record.request_id, timeout_seconds=5))
            except BaseException as exc:
                completion_errors.append(exc)

        thread = threading.Thread(target=complete, name="completion-owner")
        thread.start()
        self.assertTrue(completion_at_retry.wait(1))
        self.assertEqual(host.snapshot()[0].state, WorkerLifecycle.QUARANTINED)

        # An external retry must not enter cleanup while completion still owns
        # the lifecycle transaction, even though the record is already quarantined.
        calls_before = list(api.calls)
        self.assertEqual(host.retry_quarantined_cleanup(), (0, 1))
        self.assertEqual(api.calls, calls_before)
        self.assertEqual(host.snapshot()[0].state, WorkerLifecycle.QUARANTINED)

        release_completion.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(completion_errors, [])
        self.assertEqual(completion_results, [{"status": "success", "output": "done"}])
        self.assertEqual(host.snapshot(), ())
        for name in ("disconnect_pipe", "close_pipe", "close_job", "close_worker_handles"):
            self.assertEqual(api.calls.count(name), 1, name)

    def test_public_retry_fails_fast_during_inflight_launch(self):
        class BlockingLaunchApi(FakeHostApi):
            def __init__(self):
                super().__init__(fail_at="connect_pipe", cleanup_ok=False)
                self.block_launch = False
                self.launch_entered = threading.Event()
                self.launch_release = threading.Event()

            def create_worker_suspended(self, handler_id, arguments, bootstrap):
                worker = super().create_worker_suspended(handler_id, arguments, bootstrap)
                if self.block_launch:
                    self.launch_entered.set()
                    if not self.launch_release.wait(2):
                        raise TimeoutError("test did not release launch")
                return worker

        api = BlockingLaunchApi()
        host = self._host(api)
        with self.assertRaisesRegex(GatewayHostError, "quarantined"):
            host.launch_worker("echo", {})
        self.assertEqual(host.snapshot()[0].state, WorkerLifecycle.QUARANTINED)

        api.fail_at = None
        api.cleanup_ok = True
        api.worker = SuspendedWorker(5000, 52, 53)
        api.block_launch = True
        launched = []
        errors = []

        def launch():
            try:
                launched.append(host.launch_worker("echo", {}))
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=launch, name="launch-owner")
        thread.start()
        self.assertTrue(api.launch_entered.wait(1))
        calls_before = list(api.calls)

        # The older quarantine is visible, but an external maintenance pass
        # must not enter native cleanup while launch owns the lifecycle lock.
        self.assertEqual(host.retry_quarantined_cleanup(), (0, 1))
        self.assertEqual(api.calls, calls_before)
        self.assertEqual(host.snapshot()[0].state, WorkerLifecycle.QUARANTINED)

        api.launch_release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(launched), 1)
        self.assertEqual(launched[0].worker_pid, 5000)

        # Completion owns the lifecycle transaction and drains both records.
        self.assertEqual(host.complete_worker(launched[0].request_id, timeout_seconds=5)["status"], "success")
        self.assertEqual(host.snapshot(), ())

    def test_public_retry_fails_fast_during_shutdown_cleanup(self):
        class BlockingShutdownApi(FakeHostApi):
            def __init__(self):
                super().__init__()
                self.terminate_entered = threading.Event()
                self.terminate_release = threading.Event()

            def terminate_worker(self, worker):
                self._call("terminate_worker")
                self.terminate_entered.set()
                if not self.terminate_release.wait(2):
                    raise TimeoutError("test did not release shutdown")
                return self.cleanup_ok

        api = BlockingShutdownApi()
        host = self._host(api)
        host.launch_worker("echo", {})
        shutdown_results = []
        shutdown_errors = []

        def shutdown():
            try:
                shutdown_results.append(host.shutdown())
            except BaseException as exc:
                shutdown_errors.append(exc)

        thread = threading.Thread(target=shutdown, name="shutdown-owner")
        thread.start()
        self.assertTrue(api.terminate_entered.wait(1))
        self.assertEqual(host.snapshot()[0].state, WorkerLifecycle.QUARANTINED)
        calls_before = list(api.calls)

        # Shutdown already published quarantine, but retains the lifecycle lock.
        self.assertEqual(host.retry_quarantined_cleanup(), (0, 1))
        self.assertEqual(api.calls, calls_before)
        self.assertEqual(host.snapshot()[0].state, WorkerLifecycle.QUARANTINED)

        api.terminate_release.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(shutdown_errors, [])
        self.assertEqual(shutdown_results, [(1, 0)])
        self.assertEqual(host.snapshot(), ())
        for name in ("terminate_worker", "disconnect_pipe", "close_pipe", "close_job", "close_worker_handles"):
            self.assertEqual(api.calls.count(name), 1, name)


    def test_snapshot_waits_for_atomic_completion_state_publication(self):
        class BlockingCleanupApi(FakeHostApi):
            def __init__(self):
                super().__init__()
                self.cleanup_entered = threading.Event()
                self.allow_cleanup = threading.Event()

            def disconnect_pipe(self, connection):
                self.cleanup_entered.set()
                if not self.allow_cleanup.wait(2):
                    raise TimeoutError("test did not release cleanup")
                return super().disconnect_pipe(connection)

        state_update_entered = threading.Event()
        release_state_update = threading.Event()
        pause_consumed = [False]
        original_record_type = gateway_service_host_module.GuardianRecord

        class PausingGuardianRecord(original_record_type):
            def __setattr__(self, name, value):
                if (
                    name == "state"
                    and value is WorkerLifecycle.QUARANTINED
                    and not pause_consumed[0]
                ):
                    pause_consumed[0] = True
                    state_update_entered.set()
                    if not release_state_update.wait(2):
                        raise TimeoutError("test did not release state publication")
                super().__setattr__(name, value)

        api = BlockingCleanupApi()
        host = self._host(api)
        completion_results = []
        completion_errors = []
        snapshots = []
        snapshot_done = threading.Event()

        gateway_service_host_module.GuardianRecord = PausingGuardianRecord
        try:
            record = host.launch_worker("echo", {})

            def complete():
                try:
                    completion_results.append(
                        host.complete_worker(record.request_id, timeout_seconds=5)
                    )
                except BaseException as exc:
                    completion_errors.append(exc)

            def take_snapshot():
                snapshots.append(host.snapshot())
                snapshot_done.set()

            completion_thread = threading.Thread(target=complete)
            completion_thread.start()
            self.assertTrue(state_update_entered.wait(1))

            snapshot_thread = threading.Thread(target=take_snapshot)
            snapshot_thread.start()
            # The state/reason publication holds _lock as one transaction.
            self.assertFalse(snapshot_done.wait(0.05))

            release_state_update.set()
            self.assertTrue(api.cleanup_entered.wait(1))
            self.assertTrue(snapshot_done.wait(1))
            api.allow_cleanup.set()

            completion_thread.join(2)
            snapshot_thread.join(2)
            self.assertFalse(completion_thread.is_alive())
            self.assertFalse(snapshot_thread.is_alive())
            self.assertEqual(completion_errors, [])
            self.assertEqual(completion_results, [{"status": "success", "output": "done"}])
            self.assertEqual(len(snapshots), 1)
            self.assertEqual(len(snapshots[0]), 1)
            published = snapshots[0][0]
            self.assertEqual(published.state, WorkerLifecycle.QUARANTINED)
            self.assertEqual(published.reason, "Worker completed; cleanup pending")
            self.assertEqual(host.snapshot(), ())
        finally:
            release_state_update.set()
            api.allow_cleanup.set()
            gateway_service_host_module.GuardianRecord = original_record_type


if __name__ == "__main__": unittest.main()

