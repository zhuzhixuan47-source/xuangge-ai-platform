# H2-C Guardian Pipe Contract Input Hardening r1

## Scope

Tighten two pure-Python validation boundaries in `windows_named_pipe.py`. No Named Pipe was created, no service was registered or started, no ACL or system setting was changed, and no credentials/TPM were accessed.

## Findings and changes

1. `HandshakeRegistry.consume(request_id, challenge, worker_pid)` previously compared `worker_pid` using Python equality only. Because `bool` is an `int` subclass and floats compare equal to integral values, values such as `True` or `1.0` could compare equal to PID `1`. `consume` now requires `type-compatible exact positive int` semantics (`bool` rejected, non-int rejected, PID > 0) before consuming the challenge. A malformed PID does not burn a valid pending challenge; an actual wrong positive integer still follows the existing single-use consume-and-reject behavior.
2. `validate_gateway_response` previously used set membership on an untyped `status`; an array/dict status could raise raw `TypeError` instead of the contract's `NamedPipeError`. It now validates both expected and received request IDs as lowercase 128-bit hex strings, requires exact string status before allowlist membership, and retains exact field-set/result-object checks.

## Verification

- `tests.test_windows_named_pipe`: 29/29 PASS.
- Python 3.12 `compileall -q src tests`: PASS.
- Full offline platform unittest: 730 tests / 34.470s / OK / exit 0.
- The full suite's argparse usage/error output for unsupported `payment` action is expected negative CLI coverage, not a test failure.

## Limits

This is contract-layer input validation only. It does not implement a production Guardian server, crypto provider, durable replay store, SCM service, real Service SID positive token path, TPM transport, independent Guardian process, or authenticated production IPC. H2-C remains FAIL / OPEN.
