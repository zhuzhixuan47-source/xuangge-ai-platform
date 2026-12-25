# H2-C Malformed Worker Factory Stream Close Quarantine R1

## Finding
When a process factory returned a malformed/colliding Worker object, the adapter attempted termination and then closed stdin/stdout before retaining an unresolved record. A stream close that performed its side effect and then raised could be retried by `retry_unresolved_resource_cleanup()`. More seriously, `KeyboardInterrupt`/other non-`Exception` BaseException during launcher or stream cleanup could escape before the partial Worker and acquisition token were registered in `_unresolved`, losing the adapter's recovery reference.

## Change
- The malformed factory cleanup path now catches `BaseException` around native termination, stream close, and acquisition release long enough to record an unresolved owner record before propagating interruption-class exceptions.
- Stream close exceptions record the exact stream names in `stream_close_unknown` and force `handle_alias` quarantine for the unresolved record. The maintenance retry path refuses to touch any resource with an aliased handle or uncertain stream close outcome.
- Ordinary exceptions remain contained by the existing `GatewayHostError` malformed-result response; interruption-class exceptions are re-raised unchanged only after the unresolved record and strong references are safely retained.
- Acquisition release is attempted only after all required cleanup steps are positively confirmed. A release exception leaves the record retained.

## Regression coverage
- Duplicate PID with distinct native handles + stdin close side-effect then RuntimeError: unresolved record contains `stdin` unknown, token retained, maintenance does not call close again.
- Duplicate PID with distinct native handles + stdout close side-effect then KeyboardInterrupt: unresolved record is retained before the interrupt propagates, token remains unreleased, maintenance does not retry stream close.

## Validation
- Gateway Adapter focused suite: 42/42 PASS.
- Python 3.12 compileall `src tests tools/probes`: PASS.
- Full offline suite: 816 tests PASS, exit 0 (34.026s).

## Limits
Quarantine is process-local and intentionally retains resources when close outcome is uncertain. It does not prove native handles are closed or provide durable recovery after process exit. Fake factory/stream tests are not production Windows/Guardian/SCM validation. H2-C remains FAIL/OPEN; no service registration/start or SCM/ACL/firewall/TPM/credential/network/system configuration changes were made.
