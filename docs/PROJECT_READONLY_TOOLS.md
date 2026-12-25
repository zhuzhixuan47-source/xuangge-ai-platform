# Project Read-only Tools (Phase 2.3)

## Scope

Three static production Handler IDs are registered: `project.list_directory`, `project.read_text`, and `project.read_test_result`. The `create_project_readonly_gateway()` factory composes them with `ToolGateway` and `GatewayServiceHostExecutor`; it establishes the pinned service identity before any invocation. Approval tickets, `project.read` capability checks, exact argument schemas, parameter digests, durable started/completed audit rows, hard Worker deadlines, and unknown-outcome handling remain in the existing gateway path.

## File boundary

- Paths are relative to the fixed repository root; absolute paths, drive/UNC paths, traversal, hidden components, denied directories, and reparse/symbolic links are rejected.
- Win32 trailing-dot/space aliases are rejected before denylist checks (for example `secrets.` and `node_modules.`).
- Text reads are UTF-8 only, restricted to an explicit text suffix allowlist, capped at 256 KiB input and 64 KiB output.
- The file is revalidated after open; the opened object must be a regular non-reparse file and its identity must match the pre-open object when the platform exposes stable device/inode identifiers. The read itself is capped at MAX_TEXT_BYTES + 1 to prevent growth-after-stat from causing an unbounded read.
- Directory listing is capped at 100 entries. Test-result reads are limited to `test-results/` or `artifacts/test-results/`.
- No write, delete, shell, arbitrary HTTP, credential, or trading operation is exposed.

## Verification

- `test_project_readonly_handlers.py`: 8/8 PASS after this change.
- `test_production_tool_executor.py`: 5/5 PASS.
- `test_tool_gateway.py`: 20/20 PASS.
- `test_gateway_service_host.py`: 40/40 PASS.
- Full `python -m unittest discover -s tests -v`: completed with exit code 0.
- `python -m compileall -q src tests`: PASS.

## Activation boundary (important)

This is not yet a production-enabled service. Repository search found no production call site for `create_project_readonly_gateway()`; current direct calls are tests. `Win32GatewayHostAdapter` defaults `allow_process_creation=False`, and no Windows SCM/service startup wiring has been established here. Do not mark the tools as available to agents or enable Worker creation until a dedicated service composition/startup path is implemented and its service identity, lifecycle shutdown, allowlist narrowing, and end-to-end authenticated Worker Pipe behavior are verified.

No real credentials, API calls, network access, user data, trading accounts, or external actions were used or enabled in this work.
