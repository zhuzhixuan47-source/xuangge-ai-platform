# H2-C Partial Pipe Retirement / Maintenance Fence R1

## Finding

A partial OVERLAPPED Event reservation can be selected by `ResourceQuarantineRegistry.retry_partial_pending()` while another thread calls `discard_partial()` for the same retention ID. Before this fix, `discard_partial()` could remove the registry entry and release the parent Pipe operation reservation while maintenance was still inside the native Event `CloseHandle` call. That could make the parent Pipe appear quiescent too early.

## Fix

`discard_partial()` now takes the same `_maintenance_lock` used by `retry_partial_pending()` and `retry_pending()` before it removes the retention record or releases the parent Pipe operation. A concurrent discard therefore waits until maintenance confirms Event closure or leaves the record retained. The lock order is consistently maintenance lock ? registry lock.

## Verification

- Added deterministic two-thread regression with a blocked Event CloseHandle. Concurrent discard remains blocked; the Pipe reservation remains active; after native close is confirmed, maintenance retires the reservation and the waiting discard becomes a harmless no-op.
- Focused resource-acquisition suite result recorded after execution.

## Boundaries

This is an in-process maintenance/retirement fence. It does not create a cross-process durable quarantine ledger or an independent Guardian owner. No production service, SCM, ACL, TPM, or system configuration is changed. H2-C remains FAIL / OPEN.
