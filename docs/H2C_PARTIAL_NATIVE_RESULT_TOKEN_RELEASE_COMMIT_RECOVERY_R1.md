# H2-C Partial Native Result Token Release Commit Recovery R1

Date: 2026-12-21

## Finding

Independent read-only review of the prior partial native result cleanup checkpoint identified an OPEN/P2 boundary: after both native HANDLEs had been positively closed and their numeric fields set to zero, `cleanup_partial_result()` called `ResourceAcquisition.release("adapter")`. If release raised before commit, a retry could not proceed because the method required a positive process HANDLE. If release committed `_released=True` and then `KeyboardInterrupt` occurred before return, subsequent calls rejected the already-released token before acknowledging the fully retired resource.

## Change

- If both process and thread HANDLE fields are exactly zero and no unknown-close flag is set, cleanup now performs token-only retirement. No native terminate/wait/close operation is repeated.
- If the token is already released, cleanup acknowledges success only when both HANDLE fields are zero and neither unknown-close flag is set; otherwise it remains fail-closed.
- If token release fails before commit, cleanup returns False while preserving the unreleased token; a later token-only retry can complete retirement.
- If release commits and then interruption occurs, the next call acknowledges the committed token and fully retired handles without repeating any native operation or token release.

## Regression coverage

- Release raises RuntimeError before commit; retry completes token-only retirement and native close calls remain exactly once each.
- Release commits then raises KeyboardInterrupt; retry acknowledges completion, with no repeated native close or release call.

## Validation

- Suspended Process tests: 21/21 PASS.
- Python 3.12 compileall (`src tests tools/probes`): PASS.
- Full offline unittest suite: 824 tests PASS, exit 0 (34.278s).

## Limits

The acquisition token is in-process state, not a durable transaction log. This does not provide process-crash recovery or prove production Windows HANDLE state. Fake API/token fault injection is not production Guardian/SCM evidence. No service was registered or started; no SCM, ACL, firewall, TPM, credentials, network endpoint, or system configuration was changed. H2-C remains FAIL/OPEN.
