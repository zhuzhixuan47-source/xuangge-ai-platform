# H2-C Worker Request Send Unknown-Outcome Quarantine R1

Date: 2026-12-21

## Finding

`Win32GatewayHostAdapter.authenticate_pipe_peers()` performs the one-time authenticated Worker request as `stdin.write()` -> `flush()` -> `close()`, and only then sets `request_sent=True` and retains the authenticated pipe session. If write/flush/close raises after a partial or complete side effect, the old state allowed a caller to retry authentication and send the same one-time request again. A close exception could also bypass the stream-close unknown marker used by Worker cleanup.

## Change

- `_WorkerState` now tracks `request_send_outcome_unknown` independently from `request_sent`.
- Retain the authenticated `pipe_session` before the first potentially partial send operation.
- Treat any `BaseException` from write, flush, or close as an ambiguous one-time request delivery and set `request_send_outcome_unknown` before propagation.
- If `stdin.close()` itself raises, also add `stdin` to `stream_close_outcome_unknown`, so Worker cleanup does not repeat an uncertain stream close.
- Reject every subsequent authentication/send attempt when the request was sent or its delivery outcome is unknown. The request is never replayed on the same Worker.
- Preserve normal successful send behavior and start the output reader only after write, flush, and close all succeed.

## Regression coverage

1. Side-effect-then-`RuntimeError` from stdin close: session retained, send outcome marked unknown, stream close quarantined, no repeated close, no authentication retry.
2. Partial stdin write followed by `RuntimeError`: session retained, send outcome marked unknown, no second write or authentication handshake.
3. Existing authentication-required-before-send test remains passing.

## Verification

- Focused request-send tests: 3/3 PASS (including the existing authentication gate test).
- Gateway Adapter suite: 57/57 PASS.
- Python 3.12 compileall (`src tests tools/probes`): PASS.
- Full offline unittest suite: 840/840 PASS, exit code 0, 34.316s.
- Existing CLI argparse diagnostic remains in test output: `xg-platform submit` rejects the invalid action `payment`; it does not fail the unittest suite.

## Files

- `src/xg_platform/windows_gateway_host_adapter.py`
- `tests/test_windows_gateway_host_adapter.py`
- `docs/H2C_WORKER_REQUEST_SEND_UNKNOWN_QUARANTINE_R1.md`

## Safety boundary

This is an in-process state fence and Fake-stream regression coverage. It does not prove delivery status at the remote Worker, provide crash-persistent recovery, or establish production Guardian/SCM operation. No service was started or registered; no SCM, ACL, TPM, system configuration, network exposure, credentials, or real trading/API actions were changed.
