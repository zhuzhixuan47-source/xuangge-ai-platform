# M-01 Pipe Partial Resource Retention R1

## Scope

Close the exception window where `new_overlapped()` succeeds but construction of `OverlappedOperationBundle` raises in the Transport or Connection path. This change does not implement Guardian persistence or real Win32 acceptance.

## Design

- Before acquiring an Event, allocate and register `PartialOperationRetention` with strong references to the parent Pipe bundle, API object, operation buffer (when present), and operation kind.
- After Event creation and OVERLAPPED allocation, write those native references into the pre-registered record before attempting the operation bundle constructor.
- If bundle construction fails before any I/O submission, attempt Event close. Remove the partial record only when `close_handle(event) is True`. If close fails or raises, keep the record and all references.
- `ResourceQuarantineRegistry.retry_partial_pending()` performs bounded, serialized close retries. It does not query OVERLAPPED completion because the operation has not been submitted to the kernel.
- `for_pipe()` includes partial records, preventing the parent Pipe handle from being closed while an Event/OVERLAPPED partial remains unresolved.
- Adapter maintenance calls partial retry after its existing typed-operation drain/close maintenance.

## Verification

- Transport and Connection each have deterministic `MemoryError` injection at `OverlappedOperationBundle` construction.
- Close success: original construction exception propagates; partial record is removed.
- Close failure: the pre-registered record retains Pipe/API/Event/OVERLAPPED/buffer references; no `start_read`, `start_write`, or `start_connect` occurs; a later confirmed close removes the record.
- Complete offline test suite: 389/389 passed; compileall passed.

## Limits

A preallocated record narrows the allocation-after-acquisition gap but cannot guarantee recovery if interpreter/process-wide memory exhaustion also prevents initial record/container allocation or normal exception handling. All tests use Fake APIs. No real Win32 resource fault injection, SCM, Guardian process, durable ledger, cross-process ownership transfer, or crash/restart recovery was performed.

## 2026-12-19 主线整改：PR-01 Adapter partial retention 计数

- 聊天5对 Pipe Partial Resource Retention r1 的独立复验发现 PR-01：`retry_unresolved_resource_cleanup()` 已调用 `retry_partial_pending()`，但返回值只统计 `_unresolved` 与 typed quarantine snapshot，漏掉 `partial_snapshot()`；Event CloseHandle 失败且 partial record 仍被强引用保留时，方法可能错误返回 0。
- 修复：返回值统一统计三类尚存资源：Adapter `_unresolved`、typed Pipe quarantine snapshot、partial retention snapshot。资源只有在 CloseHandle 确认成功并由 registry 移除后才不再计数。
- 新增 Adapter 级回归 `test_adapter_retry_count_includes_retained_partial_operations`：首次 Event CloseHandle 返回 False，partial record 保留且返回 1；第二次 CloseHandle 返回 True，record 移除且返回 0。
- 修改文件：`src/xg_platform/windows_gateway_host_adapter.py`、`tests/test_windows_gateway_host_adapter.py`。
- 修改前备份：`backups/pipe_r1_pr01_count_prechange_<timestamp>/`，包含上述两个原文件。
- 定向回归：1/1 PASS；完整主线离线 unittest：391/391 PASS，0 failures、0 errors；compileall PASS。
- 本次仍仅 Fake API / 离线验证；没有创建真实 Win32 资源、安装/启动服务或 Guardian、修改 ACL/防火墙/端口、接入真实 API/Make 执行/交易/资金服务。
- 聊天5独立复验要求：对新检查点独立核对 SHA-256、ZIP CRC/路径安全/敏感文件排除、独立解压、compileall、完整 391 项 unittest；重点复验 PR-01 的失败保留返回 1、成功清理后返回 0，并回归 Pipe partial retention / quarantine / 父 Pipe close guard。
