"""Bounded, fail-closed Windows Job termination confirmation policy.

This policy can confirm an empty Job when Win32 queries work. It cannot promise
termination if the kernel APIs themselves block or remain unavailable; callers
must retain the Job handle and capacity reservation when confirmation fails.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class TerminationReport:
    confirmed: bool
    attempts: int
    elapsed_seconds: float
    active_processes: int | None
    reason: str


class JobTerminationController:
    def __init__(self, *, timeout_seconds: float = 0.5,
                 retry_interval_seconds: float = 0.025,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) or not 0.05 <= timeout_seconds <= 5:
            raise ValueError("termination timeout must be 0.05 to 5 seconds")
        if isinstance(retry_interval_seconds, bool) or not isinstance(retry_interval_seconds, (int, float)) or not 0.001 <= retry_interval_seconds <= 0.25:
            raise ValueError("termination retry interval must be 0.001 to 0.25 seconds")
        self._timeout = float(timeout_seconds)
        self._interval = float(retry_interval_seconds)
        self._clock = clock
        self._sleep = sleep

    def terminate_and_confirm(self, job_handle: int, *,
                              terminate: Callable[[int], bool],
                              active_processes: Callable[[int], int]) -> TerminationReport:
        if type(job_handle) is not int or job_handle <= 0:
            raise ValueError("a valid Job handle is required")
        started = self._clock()
        deadline = started + self._timeout
        attempts = 0
        last_count: int | None = None
        errors = 0
        while True:
            attempts += 1
            try:
                terminate(job_handle)
            except BaseException:
                errors += 1
            try:
                count = active_processes(job_handle)
                if type(count) is not int or count < 0:
                    raise ValueError("invalid active process count")
                last_count = count
                if count == 0:
                    return TerminationReport(True, attempts, max(0.0, self._clock() - started), 0,
                                             "job_empty_confirmed")
            except BaseException:
                errors += 1
            now = self._clock()
            if now >= deadline:
                reason = "active_processes_remain" if last_count not in (None, 0) else "termination_confirmation_unavailable"
                if errors:
                    reason += "_with_api_errors"
                return TerminationReport(False, attempts, max(0.0, now - started), last_count, reason)
            self._sleep(min(self._interval, max(0.0, deadline - now)))
