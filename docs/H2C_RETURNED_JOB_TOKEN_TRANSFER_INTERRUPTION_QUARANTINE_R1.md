# H2-C Returned Job Token Transfer Interruption Quarantine R1

Date: 2026-12-21

## Finding

The successful-return path of Win32GatewayHostAdapter.create_kill_on_close_job() adopted a factory-provided ResourceAcquisition. If acquisition.transfer(owner, adapter) raised KeyboardInterrupt or another BaseException, the exception escaped before the adapter inserted an unresolved owner record. The returned Job and token could therefore lose the adapter's recovery strong references. The existing factory-exception partial-token path already quarantined transfer failures, but the returned-object path did not.

## Change

- Initialize a per-call transfer error before validating the returned acquisition.
- Catch BaseException from the ownership transfer attempt.
- Before propagating a non-Exception interruption, append job_invalid_acquisition to _unresolved, retain both the returned Job and its acquisition token, and set handle_alias=True.
- Preserve the existing GatewayHostError behavior for ordinary transfer exceptions.
- The maintenance path sees handle_alias=True and retains the complete record without closing the native Job or releasing the token.

## Regression

Added test_returned_job_token_transfer_keyboard_interrupt_is_quarantined_before_propagation:
- A returned Job carries a factory-owned token.
- Transfer raises KeyboardInterrupt.
- The interruption is propagated only after the quarantine record is committed.
- Both Job and token references remain retained; maintenance does not close the Job or release the token.

## Verification

- Gateway Adapter focused suite: 53/53 PASS.
- Python 3.12 compileall (src, tests, tools/probes): PASS.
- Full offline unittest suite: 835/835 PASS, exit code 0.
- A pre-fix test run exposed an uninitialized local in the first patch attempt; it was corrected, and the final focused and full runs above are after that correction.
- An existing CLI argparse diagnostic mentioning invalid action payment appears during the suite, but the suite completes with 835 tests OK and exit code 0. This output noise remains a separate follow-up, not evidence of this checkpoint failing.

## Limits

This quarantine is in-process only. It does not prove the final Windows HANDLE state and does not provide durable recovery after owner-process crash. Fake/injected API tests are not production Windows, Guardian, or SCM acceptance. H2-C remains FAIL/OPEN.
