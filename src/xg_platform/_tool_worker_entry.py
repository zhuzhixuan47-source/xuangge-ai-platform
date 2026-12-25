"""Private child-process entry point. Not an external command interface."""
from __future__ import annotations

import contextlib
import importlib
import json
import os
import sys
from pathlib import Path

_TRUSTED_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_TRUSTED_SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_TRUSTED_PROJECT_ROOT))
sys.path.insert(0, str(_TRUSTED_SRC))
from xg_platform.worker_handler_registry import STATIC_HANDLER_REGISTRY


def _unique_json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON object key")
        result[key] = value
    return result


def _reject_json_constant(value):
    raise ValueError("non-standard JSON constant")


def _strict_json_loads(raw):
    return json.loads(
        raw, object_pairs_hook=_unique_json_object,
        parse_constant=_reject_json_constant,
    )


def _main() -> int:
    if len(sys.argv) != 3:
        return 20
    handler_id, max_chars_raw = sys.argv[1:]
    try:
        if handler_id not in STATIC_HANDLER_REGISTRY:
            return 21
        module_name, function_name = STATIC_HANDLER_REGISTRY[handler_id]
        max_chars = int(max_chars_raw)
        if not 1 <= max_chars <= 100_000:
            return 22
        line = sys.stdin.buffer.readline(64 * 1024 + 1)
        if not line or len(line) > 64 * 1024 or not line.endswith(b"\n"):
            return 23
        request = _strict_json_loads(line.decode("utf-8"))
        if not isinstance(request, dict) or set(request) != {"arguments"}:
            return 24
        arguments = request["arguments"]
        if not isinstance(arguments, dict):
            return 25
        module = importlib.import_module(module_name)
        handler = getattr(module, function_name, None)
        if not callable(handler):
            return 26
        with contextlib.redirect_stdout(sys.stderr):
            output = handler(arguments)
        if not isinstance(output, str) or len(output) > max_chars:
            return 27
        response = {"status": "success", "output": output}
    except Exception as exc:
        response = {
            "status": "failed",
            "error_type": type(exc).__name__[:64],
            "output": "",
        }
    except BaseException:
        return 28
    try:
        raw = json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()
        return 0
    except Exception:
        return 29


def connect_worker_pipe_from_environment(*, pipe_api=None, identity_api=None, transport=None):
    """Connect only when a complete request-bound bootstrap is present."""
    pipe_name = os.environ.get("XG_WORKER_PIPE_NAME")
    gateway_pid_raw = os.environ.get("XG_GATEWAY_PID")
    if pipe_name is None and gateway_pid_raw is None:
        return None
    if not pipe_name or not gateway_pid_raw or not gateway_pid_raw.isascii() or not gateway_pid_raw.isdecimal():
        raise ValueError("Worker Pipe bootstrap environment is incomplete")
    gateway_pid = int(gateway_pid_raw)
    if not 1 <= gateway_pid <= 0x7FFFFFFF:
        raise ValueError("Worker Pipe bootstrap Gateway PID is invalid")
    from xg_platform.windows_service_identity import ServiceIdentity
    from xg_platform.windows_worker_pipe_client import connect_worker_pipe_session
    pinned_sid = ServiceIdentity().resolve_sid(identity_api)
    return connect_worker_pipe_session(
        pipe_name=pipe_name,
        worker_pid=os.getpid(),
        expected_gateway_pid=gateway_pid,
        service_sid=pinned_sid,
        pipe_api=pipe_api,
        identity_api=identity_api,
        transport=transport,
    )


def main() -> int:
    try:
        session = connect_worker_pipe_from_environment()
    except Exception:
        return 30
    # Never fall back to unauthenticated local execution. A successful return
    # from connect_worker_pipe_session is the only accepted authentication path.
    if session is None:
        return 30
    try:
        return _main()
    finally:
        session.close()


if __name__ == "__main__":
    raise SystemExit(main())
