import unittest
from xg_platform.windows_suspended_process import (
    WindowsSuspendedProcessLauncher, NativeSuspendedProcess, SuspendedProcessError,
    CREATE_SUSPENDED, EXTENDED_STARTUPINFO_PRESENT, ResourceAcquisition,
    SuspendedProcessAcquisitionError, SuspendedProcessError, SuspendedWorkerProcess,
    create_suspended_worker_process,
)

class FakeApi:
    def __init__(self): self.calls=[]; self.resume_result=1; self.result=NativeSuspendedProcess(900,90,91)
    def create_suspended(self,application,command_line,cwd,environment,std_handles):
        self.calls.append(("create",application,command_line,cwd,environment,std_handles)); return self.result
    def resume_thread(self,handle): self.calls.append(("resume",handle)); return self.resume_result
    def terminate_process(self,handle,code): self.calls.append(("terminate",handle,code)); return True
    def wait_process(self,handle,timeout): self.calls.append(("wait",handle,timeout)); return True
    def close_handle(self,handle): self.calls.append(("close",handle)); return True

class SuspendedProcessTests(unittest.TestCase):
    def _create(self,api):
        return WindowsSuspendedProcessLauncher(api).create(
            [r"C:\Python\python.exe","-I","worker.py","safe id"],cwd=r"C:\work",
            environment={"SystemRoot":r"C:\Windows","PATH":r"C:\Windows\System32"},
            stdin_handle=10,stdout_handle=11,stderr_handle=12)
    def test_create_uses_explicit_three_handle_allowlist(self):
        api=FakeApi(); proc=self._create(api)
        call=api.calls[0]
        self.assertEqual(call[0],"create"); self.assertEqual(call[-1],(10,11,12))
        self.assertEqual(proc,NativeSuspendedProcess(900,90,91))
    def test_resume_requires_exactly_one_previous_suspend_count(self):
        api=FakeApi(); launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        launcher.resume(proc); self.assertIn(("resume",91),api.calls)
        self.assertEqual(proc.thread_handle,0)
        api.resume_result=0
        with self.assertRaises(SuspendedProcessError): launcher.resume(proc)
    def test_resume_commit_prevents_second_resume_when_thread_close_returns_false(self):
        api=FakeApi(); close_calls=[]
        def close_once_false(handle):
            close_calls.append(handle)
            return len(close_calls) > 1
        api.close_handle=close_once_false
        launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        with self.assertRaises(SuspendedProcessError):
            launcher.resume(proc)
        self.assertTrue(proc.resume_committed)
        self.assertEqual(proc.thread_handle,91)
        self.assertEqual(sum(1 for c in api.calls if c[0]=="resume"),1)
        launcher.resume(proc)
        self.assertEqual(proc.thread_handle,0)
        self.assertEqual(sum(1 for c in api.calls if c[0]=="resume"),1)
        self.assertEqual(close_calls,[91,91])

    def test_resume_commit_unknown_close_never_retries_resume_or_close(self):
        api=FakeApi(); close_calls=[]
        def close_after_side_effect(handle):
            close_calls.append(handle)
            raise KeyboardInterrupt("close interrupted after side effect")
        api.close_handle=close_after_side_effect
        launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        with self.assertRaises(KeyboardInterrupt):
            launcher.resume(proc)
        self.assertTrue(proc.resume_committed)
        self.assertTrue(proc.thread_handle_close_outcome_unknown)
        with self.assertRaises(SuspendedProcessError):
            launcher.resume(proc)
        self.assertEqual(sum(1 for c in api.calls if c[0]=="resume"),1)
        self.assertEqual(close_calls,[91])

    def test_invalid_or_duplicate_handles_rejected_before_native_call(self):
        api=FakeApi(); launcher=WindowsSuspendedProcessLauncher(api)
        with self.assertRaises(ValueError): launcher.create([r"C:\Python\python.exe"],cwd=r"C:\work",environment={},stdin_handle=1,stdout_handle=1,stderr_handle=2)
        self.assertEqual(api.calls,[])
    def test_relative_application_rejected(self):
        api=FakeApi(); launcher=WindowsSuspendedProcessLauncher(api)
        with self.assertRaises(ValueError): launcher.create(["python.exe"],cwd=r"C:\work",environment={},stdin_handle=1,stdout_handle=2,stderr_handle=3)
        self.assertEqual(api.calls,[])
    def test_termination_requires_wait_confirmation_before_closing_handles(self):
        api=FakeApi(); launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        self.assertTrue(launcher.terminate_and_close(proc))
        self.assertLess(api.calls.index(("wait",90,1000)),api.calls.index(("close",91)))
        self.assertLess(api.calls.index(("close",91)),api.calls.index(("close",90)))
        self.assertEqual((proc.thread_handle,proc.process_handle),(0,0))
    def test_thread_handle_close_failure_does_not_close_process_handle(self):
        api=FakeApi(); api.close_handle=lambda handle:False
        launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        self.assertFalse(launcher.terminate_and_close(proc))
        self.assertEqual(proc.process_handle,90)

    def test_launcher_thread_close_unknown_after_side_effect_is_not_retried(self):
        api=FakeApi(); calls=[]
        def close_after_side_effect(handle):
            calls.append(handle); raise KeyboardInterrupt("after close side effect")
        api.close_handle=close_after_side_effect
        launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        with self.assertRaises(KeyboardInterrupt): launcher.terminate_and_close(proc)
        self.assertTrue(proc.thread_handle_close_outcome_unknown)
        self.assertEqual(proc.thread_handle,91)
        self.assertFalse(launcher.terminate_and_close(proc))
        self.assertEqual(calls,[91])

    def test_launcher_process_close_unknown_after_side_effect_is_not_retried(self):
        api=FakeApi(); calls=[]
        def close_after_thread_then_process(handle):
            calls.append(handle)
            if handle == 90: raise KeyboardInterrupt("after process close side effect")
            return True
        api.close_handle=close_after_thread_then_process
        launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        with self.assertRaises(KeyboardInterrupt): launcher.terminate_and_close(proc)
        self.assertEqual(calls,[91,90])
        self.assertTrue(proc.process_handle_close_outcome_unknown)
        self.assertEqual(proc.process_handle,90)
        self.assertFalse(launcher.terminate_and_close(proc))
        self.assertEqual(calls,[91,90])

    def test_resume_thread_close_unknown_blocks_resume_and_termination_retry(self):
        api=FakeApi(); calls=[]
        def close_after_side_effect(handle):
            calls.append(handle); raise KeyboardInterrupt("after close side effect")
        api.close_handle=close_after_side_effect
        launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        with self.assertRaises(KeyboardInterrupt): launcher.resume(proc)
        self.assertTrue(proc.thread_handle_close_outcome_unknown)
        with self.assertRaises(SuspendedProcessError): launcher.resume(proc)
        self.assertFalse(launcher.terminate_and_close(proc))
        self.assertEqual(calls,[91])
        self.assertEqual(sum(1 for c in api.calls if c[0]=='resume'),1)

    def test_process_handle_close_unknown_outcome_is_not_retried(self):
        from xg_platform.windows_suspended_process import _NativeHandle
        api=FakeApi(); calls=[]
        def close_after_side_effect(handle):
            calls.append(handle)
            raise KeyboardInterrupt("after native close side effect")
        api.close_handle=close_after_side_effect
        handle=_NativeHandle(90,api)
        with self.assertRaises(KeyboardInterrupt): handle.Close()
        self.assertTrue(handle.close_outcome_unknown)
        with self.assertRaises(SuspendedProcessError): handle.Close()
        self.assertEqual(calls,[90])

    def test_thread_handle_close_unknown_outcome_is_not_retried(self):
        api=FakeApi(); calls=[]
        def close_after_side_effect(handle):
            calls.append(handle)
            raise KeyboardInterrupt("after native close side effect")
        api.close_handle=close_after_side_effect
        launcher=WindowsSuspendedProcessLauncher(api)
        native=NativeSuspendedProcess(900,90,91)
        proc=SuspendedWorkerProcess(launcher,native,None,None,["worker"])
        with self.assertRaises(KeyboardInterrupt): proc.close_thread_handle()
        self.assertTrue(proc._thread_handle_close_outcome_unknown)
        self.assertEqual(proc._native.thread_handle,91)
        with self.assertRaises(SuspendedProcessError): proc.close_thread_handle()
        self.assertEqual(calls,[91])

    def test_unconfirmed_exit_retains_process_handles(self):
        api=FakeApi(); api.wait_process=lambda *_:False
        launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        self.assertFalse(launcher.terminate_and_close(proc))
        self.assertFalse(any(c[0]=="close" for c in api.calls))

    def test_create_transfer_interruption_preserves_acquisition_on_exception(self):
        from unittest.mock import patch
        api=FakeApi()
        original=ResourceAcquisition.transfer
        def interrupt_transfer(token,expected,new):
            if expected == "launcher" and new == "worker_factory":
                raise KeyboardInterrupt("launcher ownership transfer interrupted")
            return original(token,expected,new)
        with patch.object(ResourceAcquisition,"transfer",interrupt_transfer):
            with self.assertRaises(SuspendedProcessAcquisitionError) as caught:
                self._create(api)
        self.assertIs(caught.exception.acquisition.resource,api.result)
        self.assertEqual(caught.exception.acquisition.owner,"launcher")
        self.assertFalse(caught.exception.acquisition.released)
        self.assertIsInstance(caught.exception.transfer_error,KeyboardInterrupt)

    def test_malformed_native_result_is_transferred_as_owned_partial_result(self):
        api=FakeApi()
        api.result=NativeSuspendedProcess(0,90,91)
        launcher=WindowsSuspendedProcessLauncher(api)
        with self.assertRaises(SuspendedProcessAcquisitionError) as caught:
            self._create(api)
        acquisition=caught.exception.acquisition
        self.assertIs(acquisition.resource,api.result)
        self.assertEqual(acquisition.owner,"launcher")
        self.assertFalse(acquisition.released)
        self.assertFalse(any(call[0]=="close" for call in api.calls))

    def test_factory_cleanup_interrupt_preserves_native_acquisition(self):
        import os
        from unittest.mock import patch
        api=FakeApi(); launcher=WindowsSuspendedProcessLauncher(api)
        def fail_fdopen(*args,**kwargs): raise RuntimeError("wrapper stream construction failed")
        def close_after_side_effect(handle): raise KeyboardInterrupt("native cleanup interrupted after close")
        api.close_handle=close_after_side_effect
        with patch("xg_platform.windows_suspended_process.os.fdopen",side_effect=fail_fdopen):
            with self.assertRaises(SuspendedProcessAcquisitionError) as caught:
                create_suspended_worker_process(
                    [r"C:\Python\python.exe","worker.py"],cwd=r"C:\work",
                    environment={"SystemRoot":r"C:\Windows"},launcher=launcher)
        acquisition=caught.exception.acquisition
        self.assertIs(acquisition.resource,api.result)
        self.assertEqual(acquisition.owner,"worker_factory")
        self.assertFalse(acquisition.released)
        self.assertTrue(api.result.thread_handle_close_outcome_unknown)
        self.assertEqual(api.result.thread_handle,91)
        self.assertEqual([call[0] for call in api.calls if call[0] in {"terminate","wait"}], ["terminate","wait"])

    def test_factory_local_fd_close_interrupt_does_not_bypass_native_handoff(self):
        import os
        from unittest.mock import patch
        api=FakeApi(); launcher=WindowsSuspendedProcessLauncher(api)
        real_close=os.close; close_calls=[]
        def interrupted_first_close(fd):
            close_calls.append(fd)
            if len(close_calls)==1:
                raise KeyboardInterrupt("local fd close interrupted")
            return real_close(fd)
        def fail_fdopen(*args,**kwargs): raise RuntimeError("wrapper stream construction failed")
        def native_close_interrupt(handle): raise KeyboardInterrupt("native close interrupted")
        api.close_handle=native_close_interrupt
        with patch("xg_platform.windows_suspended_process.os.fdopen",side_effect=fail_fdopen), \
             patch("xg_platform.windows_suspended_process.os.close",side_effect=interrupted_first_close):
            with self.assertRaises(SuspendedProcessAcquisitionError) as caught:
                create_suspended_worker_process(
                    [r"C:\Python\python.exe","worker.py"],cwd=r"C:\work",
                    environment={"SystemRoot":r"C:\Windows"},launcher=launcher)
        acquisition=caught.exception.acquisition
        self.assertIs(acquisition.resource,api.result)
        self.assertEqual(acquisition.owner,"worker_factory")
        self.assertFalse(acquisition.released)
        self.assertEqual(len(close_calls),6)
        self.assertTrue(api.result.thread_handle_close_outcome_unknown)
        self.assertIn("local fd close interrupted",str(caught.exception.__cause__.__context__))

    def test_resource_acquisition_rejects_wrong_owner_and_double_release(self):
        resource=object()
        token=ResourceAcquisition(resource,"factory")
        with self.assertRaises(AttributeError):
            token.resource=object()
        self.assertIs(token.resource,resource)
        with self.assertRaises(AttributeError):
            token.owner="forged-owner"
        with self.assertRaises(AttributeError):
            token.released=True
        with self.assertRaises(SuspendedProcessError):
            token.transfer("other","adapter")
        token.transfer("factory","adapter")
        token.release("adapter")
        with self.assertRaises(SuspendedProcessError):
            token.release("adapter")

    def test_partial_result_cleanup_waits_before_closing_and_releases_owner(self):
        api=FakeApi(); launcher=WindowsSuspendedProcessLauncher(api)
        raw=NativeSuspendedProcess(0,90,91)
        token=ResourceAcquisition(raw,"adapter")
        self.assertTrue(launcher.cleanup_partial_result(token))
        self.assertLess(api.calls.index(("wait",90,1000)),api.calls.index(("close",91)))
        self.assertLess(api.calls.index(("close",91)),api.calls.index(("close",90)))
        self.assertEqual((raw.thread_handle,raw.process_handle),(0,0))
        self.assertTrue(token.released)

    def test_partial_result_thread_close_unknown_is_quarantined_after_runtime_error(self):
        api=FakeApi(); calls=[]
        def close_after_side_effect(handle):
            calls.append(handle)
            if handle == 91: raise RuntimeError("thread close outcome unknown")
            return True
        api.close_handle=close_after_side_effect
        launcher=WindowsSuspendedProcessLauncher(api)
        raw=NativeSuspendedProcess(0,90,91)
        token=ResourceAcquisition(raw,"adapter")
        self.assertFalse(launcher.cleanup_partial_result(token))
        self.assertTrue(raw.thread_handle_close_outcome_unknown)
        self.assertEqual(raw.thread_handle,91)
        self.assertFalse(token.released)
        self.assertFalse(launcher.cleanup_partial_result(token))
        self.assertEqual(calls,[91])

    def test_partial_result_process_close_unknown_is_quarantined_after_runtime_error(self):
        api=FakeApi(); calls=[]
        def close_after_thread_then_process(handle):
            calls.append(handle)
            if handle == 90: raise RuntimeError("process close outcome unknown")
            return True
        api.close_handle=close_after_thread_then_process
        launcher=WindowsSuspendedProcessLauncher(api)
        raw=NativeSuspendedProcess(0,90,91)
        token=ResourceAcquisition(raw,"adapter")
        self.assertFalse(launcher.cleanup_partial_result(token))
        self.assertEqual(calls,[91,90])
        self.assertTrue(raw.process_handle_close_outcome_unknown)
        self.assertEqual(raw.process_handle,90)
        self.assertEqual(raw.thread_handle,0)
        self.assertFalse(token.released)
        self.assertFalse(launcher.cleanup_partial_result(token))
        self.assertEqual(calls,[91,90])

    def test_partial_result_token_release_failure_before_commit_can_retry(self):
        api=FakeApi(); launcher=WindowsSuspendedProcessLauncher(api)
        raw=NativeSuspendedProcess(0,90,91)
        token=ResourceAcquisition(raw,"adapter")
        real_release=token.release
        attempts=[]
        def fail_before_commit(owner):
            attempts.append(owner)
            if len(attempts)==1: raise RuntimeError("release failed before commit")
            return real_release(owner)
        token.release=fail_before_commit
        self.assertFalse(launcher.cleanup_partial_result(token))
        self.assertEqual((raw.thread_handle,raw.process_handle),(0,0))
        self.assertFalse(token.released)
        self.assertTrue(launcher.cleanup_partial_result(token))
        self.assertTrue(token.released)
        self.assertEqual(attempts,["adapter","adapter"])
        self.assertEqual([c for c in api.calls if c[0]=="close"],[ ("close",91),("close",90) ])

    def test_partial_result_token_release_interrupt_after_commit_is_acknowledged_without_native_retry(self):
        api=FakeApi(); launcher=WindowsSuspendedProcessLauncher(api)
        raw=NativeSuspendedProcess(0,90,91)
        token=ResourceAcquisition(raw,"adapter")
        real_release=token.release
        attempts=[]
        def commit_then_interrupt(owner):
            attempts.append(owner)
            real_release(owner)
            raise KeyboardInterrupt("after token release commit")
        token.release=commit_then_interrupt
        with self.assertRaises(KeyboardInterrupt): launcher.cleanup_partial_result(token)
        self.assertTrue(token.released)
        self.assertEqual((raw.thread_handle,raw.process_handle),(0,0))
        close_calls=[c for c in api.calls if c[0]=="close"]
        self.assertEqual(close_calls,[("close",91),("close",90)])
        self.assertTrue(launcher.cleanup_partial_result(token))
        self.assertEqual(attempts,["adapter"])
        self.assertEqual([c for c in api.calls if c[0]=="close"],close_calls)

    def test_partial_result_cleanup_retains_owner_when_wait_is_unconfirmed(self):
        api=FakeApi(); api.wait_process=lambda *_:False
        launcher=WindowsSuspendedProcessLauncher(api)
        raw=NativeSuspendedProcess(0,90,91)
        token=ResourceAcquisition(raw,"adapter")
        self.assertFalse(launcher.cleanup_partial_result(token))
        self.assertFalse(token.released)
        self.assertEqual((raw.thread_handle,raw.process_handle),(91,90))
        self.assertFalse(any(call[0]=="close" for call in api.calls))

    def test_partial_result_cleanup_can_retry_after_thread_close_then_process_close_failure(self):
        api=FakeApi()
        api.close_handle=lambda handle: handle==91
        launcher=WindowsSuspendedProcessLauncher(api)
        raw=NativeSuspendedProcess(0,90,91)
        token=ResourceAcquisition(raw,"adapter")
        self.assertFalse(launcher.cleanup_partial_result(token))
        self.assertEqual((raw.thread_handle,raw.process_handle),(0,90))
        self.assertFalse(token.released)
        api.close_handle=lambda handle: True
        self.assertTrue(launcher.cleanup_partial_result(token))
        self.assertEqual(raw.process_handle,0)
        self.assertTrue(token.released)




    def test_resume_api_interruption_after_possible_side_effect_is_never_retried(self):
        api=FakeApi(); resume_calls=[]; close_calls=[]
        def resume_then_interrupt(handle):
            resume_calls.append(handle)
            raise KeyboardInterrupt("ResumeThread may have committed before interruption")
        def close(handle):
            close_calls.append(handle); return True
        api.resume_thread=resume_then_interrupt
        api.close_handle=close
        launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        with self.assertRaises(KeyboardInterrupt):
            launcher.resume(proc)
        self.assertTrue(proc.resume_outcome_unknown)
        self.assertFalse(proc.resume_committed)
        with self.assertRaises(SuspendedProcessError):
            launcher.resume(proc)
        self.assertEqual(resume_calls,[91])
        self.assertEqual(close_calls,[])

        # Resume state is uncertain, but termination + wait can safely retire
        # the process and its still-owned handles without another ResumeThread.
        self.assertTrue(launcher.terminate_and_close(proc))
        self.assertEqual(resume_calls,[91])
        self.assertEqual(close_calls,[91,90])
        self.assertEqual((proc.thread_handle,proc.process_handle),(0,0))

    def test_unexpected_resume_suspend_count_is_not_retried(self):
        api=FakeApi(); resume_calls=[]
        def resume_with_extra_suspend(handle):
            resume_calls.append(handle)
            return 2
        api.resume_thread=resume_with_extra_suspend
        launcher=WindowsSuspendedProcessLauncher(api); proc=self._create(api)
        with self.assertRaises(SuspendedProcessError):
            launcher.resume(proc)
        self.assertTrue(proc.resume_outcome_unknown)
        with self.assertRaises(SuspendedProcessError):
            launcher.resume(proc)
        self.assertEqual(resume_calls,[91])


if __name__ == "__main__": unittest.main()
