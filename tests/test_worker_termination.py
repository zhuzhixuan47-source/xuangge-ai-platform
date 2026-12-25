import unittest
from xg_platform.worker_termination import JobTerminationController


class JobTerminationControllerTests(unittest.TestCase):
    def test_retries_until_job_active_process_count_reaches_zero(self):
        now = [0.0]
        active = [2, 1, 0]
        calls = []
        controller = JobTerminationController(
            timeout_seconds=0.2, retry_interval_seconds=0.05,
            clock=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay),
        )
        def terminate(handle):
            calls.append(handle)
            return True
        def query(handle):
            return active.pop(0)
        report = controller.terminate_and_confirm(77, terminate=terminate, active_processes=query)
        self.assertTrue(report.confirmed)
        self.assertEqual(report.active_processes, 0)
        self.assertEqual(report.attempts, 3)
        self.assertEqual(calls, [77, 77, 77])

    def test_job_empty_can_be_confirmed_even_if_terminate_api_reports_failure(self):
        report = JobTerminationController().terminate_and_confirm(
            78, terminate=lambda _handle: False, active_processes=lambda _handle: 0,
        )
        self.assertTrue(report.confirmed)
        self.assertEqual(report.reason, "job_empty_confirmed")

    def test_permanent_api_failure_is_bounded_and_unconfirmed(self):
        now = [0.0]
        controller = JobTerminationController(
            timeout_seconds=0.1, retry_interval_seconds=0.05,
            clock=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay),
        )
        report = controller.terminate_and_confirm(
            79,
            terminate=lambda _handle: (_ for _ in ()).throw(OSError("injected")),
            active_processes=lambda _handle: (_ for _ in ()).throw(OSError("injected")),
        )
        self.assertFalse(report.confirmed)
        self.assertIsNone(report.active_processes)
        self.assertEqual(report.reason, "termination_confirmation_unavailable_with_api_errors")
        self.assertLessEqual(report.elapsed_seconds, 0.1)

    def test_remaining_processes_are_not_reported_as_terminated(self):
        now = [0.0]
        controller = JobTerminationController(
            timeout_seconds=0.1, retry_interval_seconds=0.05,
            clock=lambda: now[0], sleep=lambda delay: now.__setitem__(0, now[0] + delay),
        )
        report = controller.terminate_and_confirm(
            80, terminate=lambda _handle: True, active_processes=lambda _handle: 1,
        )
        self.assertFalse(report.confirmed)
        self.assertEqual(report.active_processes, 1)
        self.assertEqual(report.reason, "active_processes_remain")

    def test_invalid_handles_and_api_counts_fail_closed(self):
        controller = JobTerminationController()
        with self.assertRaises(ValueError):
            controller.terminate_and_confirm(True, terminate=lambda _: True, active_processes=lambda _: 0)
        report = controller.terminate_and_confirm(
            81, terminate=lambda _: True, active_processes=lambda _: True,
        )
        self.assertFalse(report.confirmed)


if __name__ == "__main__":
    unittest.main()
