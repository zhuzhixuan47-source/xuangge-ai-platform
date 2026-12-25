# M-01 Pipe Allocation Guard r1

## Scope

This increment closes an Event-handle leak window in `Win32OverlappedTransport._perform()`. Previously, the transport created a native Event before validating the Pipe handle and before constructing/registering the parent `PipeResourceBundle`. An invalid handle or parent-bundle construction failure could therefore occur after Event acquisition but before the Event entered any cleanup or quarantine path.

## Change

- Reject bool, non-integer, zero, and negative Pipe handles before any native Event creation.
- Under the existing Pipe-bundle lock, resolve or construct and register the parent `PipeResourceBundle` before acquiring an Event.
- Only after a stable parent ownership root exists does the transport call `create_event()`. Existing OVERLAPPED allocation failure cleanup and quarantine behavior remains unchanged.

## Verification

- Added `test_invalid_pipe_handle_is_rejected_before_event_creation`, covering 0, -1, bool, and string handles and asserting `create_event` is never called.
- Pipe transport tests: 12/12 PASS.
- Full offline suite: 385/385 PASS, 0 failures, 0 errors.
- `compileall src tests`: PASS.

## Limits

This closes the parent-bundle-before-Event acquisition window. It does not prove recovery from Python allocator failure while constructing the operation bundle, nor does it implement a generic raw-resource ledger for arbitrary interpreter-level allocation failure. No real Win32 APIs, service, Guardian, or external endpoint were invoked.


## R2 增量：OVERLAPPED bundle 构造异常的预分配保留根

- 在创建 Event 前预分配并登记 `PartialOperationRetention`，其强引用字段覆盖父 Pipe bundle、API、buffer、Event handle 与 OVERLAPPED 对象。
- Transport 与 Connection 在 `new_overlapped()` 成功后构造 `OverlappedOperationBundle`；若构造异常，先尝试关闭尚未提交内核的 Event。只有 `close_handle(...) is True` 才移除 partial retention；关闭失败或抛异常时，预登记记录继续保留全部引用。
- Adapter 的 `retry_unresolved_resource_cleanup()` 除既有 typed-operation maintenance 外，增加对 partial retention 的有界关闭重试；只在 Event close 明确成功后移除记录。该路径尚未提交 I/O，因此不调用 GetOverlappedResult。
- 新增 Transport 与 Connection 两组故障注入：bundle 构造抛 MemoryError、Event close 成功、Event close 失败、强引用检查、维护重试后清理。
- Python 解释器级系统性内存耗尽可能同时阻止最初的保留记录/容器分配或解释器恢复；预分配记录降低资源取得后再分配失败的窗口，但不能承诺在任意级别的进程内存耗尽下绝对恢复。
- 当前验证仅使用 Fake API；不代表真实 Win32 资源或 Guardian/SCM 验收。
