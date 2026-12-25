"""Test-only registry for the legacy IsolatedWorkerExecutor harness.

Never add production handlers here. ToolGateway uses its separate service
registry in worker_handler_registry.py; this map is intentionally restricted
to importable tests.* modules so the legacy entry cannot gain production reach.
"""
from types import MappingProxyType

LEGACY_TEST_HANDLER_REGISTRY = MappingProxyType({
    "tests.worker_handlers:return_text": ("tests.worker_handlers", "return_text"),
    "tests.worker_handlers:write_stdout_noise": ("tests.worker_handlers", "write_stdout_noise"),
    "tests.worker_handlers:too_slow": ("tests.worker_handlers", "too_slow"),
    "tests.worker_handlers:spawn_child": ("tests.worker_handlers", "spawn_child"),
    "tests.worker_handlers:return_non_string": ("tests.worker_handlers", "return_non_string"),
    "tests.worker_handlers:read_openai_env": ("tests.worker_handlers", "read_openai_env"),
    "tests.worker_handlers:exit_abruptly": ("tests.worker_handlers", "exit_abruptly"),
    "tests.worker_handlers:corrupt_protocol_stdout": ("tests.worker_handlers", "corrupt_protocol_stdout"),
    "tests.worker_handlers:write_marker": ("tests.worker_handlers", "write_marker"),
    "tests.worker_handlers:return_long_text": ("tests.worker_handlers", "return_long_text"),
    "tests.worker_handlers:raise_runtime_error": ("tests.worker_handlers", "raise_runtime_error"),
    "echo": ("tests.worker_handlers", "return_text"),
    "noise": ("tests.worker_handlers", "write_stdout_noise"),
    "slow": ("tests.worker_handlers", "too_slow"),
    "child": ("tests.worker_handlers", "spawn_child"),
    "bad": ("tests.worker_handlers", "return_non_string"),
    "env": ("tests.worker_handlers", "read_openai_env"),
    "crash": ("tests.worker_handlers", "exit_abruptly"),
    "corrupt": ("tests.worker_handlers", "corrupt_protocol_stdout"),
    "marker": ("tests.worker_handlers", "write_marker"),
    "long": ("tests.worker_handlers", "return_long_text"),
    "runtime_error": ("tests.worker_handlers", "raise_runtime_error"),
})


if any(not module.startswith("tests.") for module, _function in LEGACY_TEST_HANDLER_REGISTRY.values()):
    raise RuntimeError("legacy worker registry may contain tests.* handlers only")
