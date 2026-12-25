"""Legacy isolated-worker entry point; not used by ToolGateway service workers."""
from __future__ import annotations

import contextlib
import importlib
import json
import sys
from pathlib import Path

_TRUSTED_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_TRUSTED_SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_TRUSTED_PROJECT_ROOT))
sys.path.insert(0, str(_TRUSTED_SRC))
from xg_platform.legacy_test_worker_registry import LEGACY_TEST_HANDLER_REGISTRY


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


def main() -> int:
    if len(sys.argv) != 3:
        return 20
    handler_id, max_chars_raw = sys.argv[1:]
    try:
        if handler_id not in LEGACY_TEST_HANDLER_REGISTRY:
            return 21
        module_name, function_name = LEGACY_TEST_HANDLER_REGISTRY[handler_id]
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


if __name__ == "__main__":
    raise SystemExit(main())
