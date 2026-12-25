# H2-B Guardian Persistent Ledger r3 ? migration reconciliation gate

## Scope

This change addresses only the r2 independent-audit finding that an r1 database could retain four legacy resource-closed flags and release capacity after opening r2 but before the first restart reconciliation.

## Changes

- r1/r2 upgrade detection considers the prior SQLite `user_version`, missing schema columns, and absence of the durable migration gate. This catches an interrupted r1 migration and an already-opened r2 database whose old flags may still be present.
- Schema migration, durable metadata initialization, clearing all four legacy resource flags, invalidating legacy worker identity generation, setting `migration_reconciliation_required=1`, and advancing `user_version` execute in one `BEGIN IMMEDIATE` transaction.
- `close_if_resources_confirmed()` fails closed unless the durable migration gate exists and is `0`. It additionally requires all four resource flags and four persisted verified evidence kinds for the exact request ID and current recovery generation. The evidence rows are written only after signature, adapter, request, resource kind, generation, and `CLOSED` value validation in `confirm_resource_closed()`.
- `recover_after_restart()` increments the generation, quarantines every non-CLOSED request, clears old flags and worker-identity generation, and clears the migration gate in the same transaction. A crash rolls the transaction back and leaves the gate closed.
- Added migration negative tests for both a direct r1 `TERMINATION_CONFIRMED` row and an already-migrated r2 database, each with all four legacy flags set. Opening the migrated ledger without recovery cannot close the row and `active_count()` remains 1. Only after a new generation and four current-generation evidence records can the row close and capacity return to 0.
- Added a negative test proving close refuses when one of the four persisted evidence records is absent, even if the boolean flags are set. Added a positive cross-path regression proving a valid Worker identity evidence row can coexist with the four required resource evidence rows without blocking close.

## Verification

- Guardian Ledger focused tests: 20/20 PASS.
- Full offline unittest suite: 411/411 PASS, 0 failures, 0 errors.
- `compileall -q src tests`: PASS.
- Validation is offline SQLite/Fake evidence only.

## Production boundary ? unchanged and not satisfied

- HMAC keys are injected for offline protocol tests. They are not a production trust root, protected key store, independent OS adapter process, or authenticated IPC.
- `TERMINATION_CONFIRMED` remains an internal ledger state transition and is not bound to a real Win32 termination observer. It is not proof that Windows resources have actually terminated or closed.
- No production Worker startup/execution integration, Guardian process, SCM service installation/start, real Worker/Job/Pipe creation, ACL/firewall/port change, public exposure, real API, Make execution, trading, or funds action was performed.
- H2-B still requires independent r3 review. M-01/H-02 remain FAIL/OPEN; W-04 remains NOT IMPLEMENTED; W-13 remains NOT TESTED; W-14 remains NOT CLOSED.
