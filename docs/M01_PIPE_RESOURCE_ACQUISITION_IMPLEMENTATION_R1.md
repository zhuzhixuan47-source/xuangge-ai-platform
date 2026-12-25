# M-01 Pipe Resource Acquisition r1 — Implementation Record

Status: partial implementation complete; Fake API / offline validation only. Real Win32 and Guardian acceptance remain NOT TESTED.

## Implemented

- Added `windows_resource_acquisition.py` with a single-owner `ResourceAcquisition` token, stable `PipeResourceBundle`, per-operation `OverlappedOperationBundle`, and structured `PartialPipeAcquisitionError` contract type.
- Pipe bundles carry a logical ID/generation, API reference, active operation IDs, unresolved operation references, and a token whose resource identity is the exact bundle.
- ConnectNamedPipe and OVERLAPPED read/write now create typed operation bundles. Unresolved cleanup retains the entire Event/OVERLAPPED/buffer/parent Pipe object graph rather than anonymous tuples.
- Adapter creates and owns the stable Pipe bundle, shares the same bundle with its connection and transport, rejects Pipe close while operations remain active/quarantined, and releases the Pipe token only after close is confirmed.
- `CancelIoEx` is treated as a request only. Hard cancellation failure quarantines immediately; `ERROR_NOT_FOUND` triggers a nonblocking completion query; `ERROR_IO_PENDING` is not treated as drained. The transport no longer calls `GetOverlappedResult(wait=True)`.
- If OVERLAPPED allocation fails after Event creation, the code attempts a confirmed Event close; if that close is not confirmed, it quarantines a typed bundle retaining the Event reference.
- Event close failure retains the typed operation bundle; no token release occurs.

## Changed files

- `src/xg_platform/windows_resource_acquisition.py` (new)
- `src/xg_platform/windows_pipe_transport.py`
- `src/xg_platform/windows_pipe_connection.py`
- `src/xg_platform/windows_gateway_host_adapter.py`
- `tests/test_windows_resource_acquisition.py` (new)
- `tests/test_windows_pipe_transport.py`
- `tests/test_windows_pipe_connection.py`
- `tests/test_windows_gateway_host_adapter.py`

## Current validation

- Resource ownership / Pipe / transport / connection / Adapter focused suite: 48 tests PASS.
- Full offline suite before the final two Adapter fail-closed refinements: 370/370 PASS.
- `compileall -q src tests`: PASS before the final two Adapter refinements; focused imports/tests after those refinements PASS.
- No real Windows Pipe/OVERLAPPED API was invoked by these tests.

## Known limitations — do not mark M-01 complete

1. The transport and connection modules still retain unresolved typed operation bundles in process-local module lists. The Adapter has the parent bundle and blocks close, but there is not yet a unified, actively serviced Adapter quarantine queue for every operation bundle or a safe drain/retry API that removes resolved entries.
2. Pipe bundle/operation tokens are process-local. There is no Guardian process, durable logical-resource ledger, crash recovery, or cross-process ownership transfer.
3. The current Pipe close path does not prove that a Guardian can recover resources after Gateway Host failure. No raw handle value is persisted (correctly), but no Guardian is implemented to hold the handles.
4. Real Win32 cancellation races, Event/OVERLAPPED lifetime, handle aliasing, CloseHandle failure, service SID, SCM, Named Pipe DACL, and end-to-end IPC have not been tested.
5. The structured `PartialPipeAcquisitionError` is a contract primitive; every factory/API failure edge has not yet been converted to raise it.
6. Existing API wrappers and injected factories need another pass to ensure every partial native acquisition is surfaced to the Adapter rather than only module-local quarantine.

## Next implementation steps

1. Replace the two module-global retained lists with one Adapter-owned typed quarantine registry and explicit registration/transfer callback.
2. Add maintenance logic that polls completion nonblocking, releases Event only after terminal completion, and then removes the operation from the parent Pipe bundle.
3. Make every partial acquisition path emit a structured exception with exact token/bundle references.
4. Add Adapter tests for duplicate Pipe handle alias, token transfer failure, unresolved-operation maintenance, and confirmed cleanup/release order.
5. Re-run the complete offline suite and package a unique immutable checkpoint for independent read-only review.
6. Keep Guardian, SCM, service SID, DACL, and real Win32 testing as separate gates.

## Safety boundary

No service was installed or started. No real Worker/Job/Pipe was created. No API credentials, network calls, Make execution, trading, payment, ACL, firewall, port, or public deployment action occurred.
