# H2-C Complete Worker / Shutdown Serialization R1

Date: 2026-12-21

## Scope

Read-only lifecycle review of the interaction between `complete_worker()`, `shutdown()`, and `retry_quarantined_cleanup()` in `GatewayServiceHost`.

## Finding

No production-code defect was established in this scope. `complete_worker()` holds `_lifecycle_lock` for its full completion transaction, and `shutdown()` acquires the same lock before marking RUNNING records and invoking cleanup. Therefore shutdown cannot take its cleanup snapshot while a completion transaction is still in progress. Native cleanup passes are separately serialized by `_cleanup_lock`; a retry pass skips records still in COMPLETING state.

## Regression coverage

Added `test_shutdown_waits_for_inflight_worker_completion_without_double_cleanup` using Events (not timing-based sleeps) to hold `wait_worker_result()` while a concurrent shutdown is started. The test verifies:

- shutdown remains blocked while completion owns the lifecycle lock;
- the record remains COMPLETING during the blocked wait;
- completion performs the resource cleanup exactly once;
- shutdown then observes an empty host and returns `(0, 0)`;
- no native termination is requested for a Worker whose Job query already reports zero active processes.

## Verification

## Results

- Gateway Service Host focused suite: **35/35 PASS**.
- Python 3.12 `compileall` over `src`, `tests`, and `tools/probes`: **PASS**.
- Full offline unittest suite: **848/848 PASS**, exit code 0 (34.76s).
- Existing CLI argparse diagnostic remains in the suite output: the test intentionally passes unsupported action `payment`; it does not fail the suite.
- No production source file was changed. The result establishes lifecycle-lock serialization in the Fake/injected API test environment only; it is not production Windows/Guardian/SCM acceptance.
