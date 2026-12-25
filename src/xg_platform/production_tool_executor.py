"""Bridge ToolGateway execution to the authenticated Windows Gateway Service Host."""
from __future__ import annotations

import time
from types import MappingProxyType
from typing import Any, Mapping

from .isolated_worker import HandlerRef, WorkerError, WorkerResult, WorkerTimeoutError
from .worker_handler_registry import STATIC_HANDLER_REGISTRY


class GatewayServiceHostExecutor:
    """Use the production Guardian/Worker Pipe lifecycle, never the test worker."""

    def __init__(self, host: Any, handlers: Mapping[str, HandlerRef]) -> None:
        if not handlers or any(not isinstance(key, str) or not key for key in handlers):
            raise ValueError("a non-empty production handler allowlist is required")
        expected = {key: value for key, value in STATIC_HANDLER_REGISTRY.items()
                    if key.startswith("xg_platform.project_readonly_handlers:")}
        normalized = {f"{ref.module}:{ref.function}": (ref.module, ref.function)
                      for ref in handlers.values()}
        if len(normalized) != len(handlers) or any(expected.get(key) != value
                                                   for key, value in normalized.items()):
            raise ValueError("executor handlers must match the closed production read-only registry")
        self._host = host
        self._handlers = frozenset(normalized)
        self._identity_established = False

    def establish_service_identity(self) -> tuple[int, str]:
        identity = self._host.establish_service_identity()
        if (not isinstance(identity, tuple) or len(identity) != 2
                or type(identity[0]) is not int or identity[0] <= 0
                or not isinstance(identity[1], str) or not identity[1]):
            raise WorkerError("Gateway service identity was not established")
        self._identity_established = True
        return identity

    def execute(self, handler_id: str, arguments: dict[str, Any], *,
                timeout_seconds: int, max_output_chars: int) -> WorkerResult:
        if not self._identity_established:
            raise WorkerError("Gateway service identity must be established before execution")
        if handler_id not in self._handlers:
            raise WorkerError("handler is outside the production read-only allowlist")
        if not isinstance(arguments, dict):
            raise WorkerError("worker arguments must be an object")
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 30:
            raise ValueError("timeout_seconds must be 1 to 30")
        if type(max_output_chars) is not int or not 1 <= max_output_chars <= 100_000:
            raise ValueError("max_output_chars must be 1 to 100000")
        started = time.monotonic()
        try:
            launch = self._host.launch_worker(handler_id, dict(arguments))
            response = self._host.complete_worker(launch.request_id, timeout_seconds=timeout_seconds)
        except Exception as exc:
            cause = exc
            while cause is not None:
                if isinstance(cause, TimeoutError):
                    raise WorkerTimeoutError("authenticated Worker exceeded its hard deadline") from exc
                cause = getattr(cause, "__cause__", None)
            raise WorkerError("authenticated production Worker failed; Guardian owns cleanup") from exc
        if not isinstance(response, dict):
            raise WorkerError("Gateway Host returned an invalid Worker result")
        duration = time.monotonic() - started
        if response.get("status") == "success" and set(response) == {"status", "output"}:
            output = response["output"]
            if not isinstance(output, str) or len(output) > max_output_chars:
                raise WorkerError("production Worker output exceeded its contract")
            return WorkerResult(output, duration, "success")
        if response.get("status") == "failed" and set(response) == {"status", "error_type", "output"}:
            error_type = response["error_type"]
            if (not isinstance(error_type, str) or len(error_type) > 64
                    or response["output"] != ""):
                raise WorkerError("production Worker failure frame is invalid")
            return WorkerResult("", duration, "failed:" + error_type)
        raise WorkerError("Gateway Host Worker response schema is invalid")
