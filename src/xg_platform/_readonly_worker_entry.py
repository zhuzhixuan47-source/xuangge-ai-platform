"""Offline read-only worker entry (dev loop only, not production).

Production execution goes through the Guardian-host executor with pipe
bootstrap authentication (_tool_worker_entry). This entry exists so the
offline AgentRuntime read-only loop can run allowlisted project read
handlers in a child process without a Listener/service. It accepts only
static-registry handler IDs for project_readonly_handlers, one JSON line
on stdin, and writes one JSON line on stdout.
"""
from __future__ import annotations

import contextlib
import importlib
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_SRC))

_ALLOWED = {
    "xg_platform.project_readonly_handlers:list_directory",
    "xg_platform.project_readonly_handlers:read_text",
    "xg_platform.project_readonly_handlers:read_test_result",
    # OKX read-only handler: transport disabled by default, fail-closed.
    "xg_platform.okx_readonly:okx_readonly_query",
    # Paper trading handler: simulated fills only, no real-order path.
    "xg_platform.paper_trading:paper_trade",
    "xg_platform.extended_readonly_handlers:search_files",
    "xg_platform.extended_readonly_handlers:grep_files",
    "xg_platform.extended_readonly_handlers:git_status",
    "xg_platform.extended_readonly_handlers:system_info",
    # Approved-write handler: re-checks human approval queue state.
    "xg_platform.write_approval:execute_approved_write",
    # Web fetch handler: allowlist+SSRF checks, transport default off.
    "xg_platform.web_fetch:web_fetch",
    # Code sandbox handlers: AST-checked, isolated, default disabled.
    "xg_platform.code_sandbox:code_run",
    "xg_platform.code_sandbox:test_run",
    # Document/data handlers: project-confined read-only parsing.
    "xg_platform.document_tools:doc_parse",
    "xg_platform.document_tools:data_analyze",
    # Built-in plugin handlers: pure text computation, read-only.
    # Plugin manifests may only reference these trusted handlers.
    "xg_platform.plugin_text_tools:word_count",
    "xg_platform.plugin_text_tools:keywords",
    "xg_platform.plugin_format_tools:convert_format",
    "xg_platform.plugin_text_analysis:sentiment",
    "xg_platform.plugin_text_analysis:summarize",
    "xg_platform.plugin_math_tools:evaluate",
    "xg_platform.plugin_math_tools:statistics_tool",
}


def main() -> int:
    if len(sys.argv) != 3:
        return 20
    handler_id, max_chars_raw = sys.argv[1:]
    if handler_id not in _ALLOWED:
        return 21
    try:
        max_chars = int(max_chars_raw)
    except ValueError:
        return 22
    if not 1 <= max_chars <= 100_000:
        return 22
    line = sys.stdin.buffer.readline(64 * 1024 + 1)
    if not line or len(line) > 64 * 1024 or not line.endswith(b"\n"):
        return 23
    try:
        request = json.loads(line.decode("utf-8"))
        if not isinstance(request, dict) or set(request) != {"arguments"} \
                or not isinstance(request["arguments"], dict):
            return 24
        module_name, function_name = handler_id.split(":", 1)
        handler = getattr(importlib.import_module(module_name), function_name)
        with contextlib.redirect_stdout(sys.stderr):
            output = handler(request["arguments"])
        if not isinstance(output, str) or len(output) > max_chars:
            response = {"status": "failed", "output": ""}
        else:
            response = {"status": "success", "output": output}
    except Exception as exc:
        response = {"status": "failed", "output": "",
                    "error_type": type(exc).__name__[:64]}
    sys.stdout.buffer.write(
        json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
