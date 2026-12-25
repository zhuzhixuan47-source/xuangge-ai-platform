# H2-C Guardian Pipe Channel Poisoning r1

## Finding

`PipeChannel` uses a length-prefixed byte stream. Its previous implementation correctly refused to retry a partially transmitted frame within the same call, but it left the channel object reusable after transport failure, EOF, cancellation, invalid framing, or malformed JSON. A later call could continue at an unknown byte offset and interpret a suffix of the failed frame as a new frame, or append a new frame after an incomplete outbound prefix. This is a stream desynchronization hazard.

## Change

- Added a shared channel poison state protected by a lock. Send and receive both check it before performing I/O and between transport chunks.
- Any read/write transport exception, EOF/invalid transport progress, read cancellation, deadline failure, invalid frame length, malformed UTF-8/JSON, duplicate JSON key, or non-object root poisons the channel.
- A failed send poisons both directions, including after a partial write. A failed receive poisons both directions, including after consuming a partial header/body or a complete but invalid frame.
- Subsequent send/receive attempts fail immediately with `NamedPipeError` and do not call the transport. There is deliberately no in-place reset/recovery API: the owner must tear down the underlying pipe handle and establish a fresh authenticated channel.
- Pure preflight errors (invalid message type, serialization failure, frame size/timeout parameter outside configured bounds) occur before transport and do not consume stream bytes.
- The transport remains responsible for honoring cancellation and bounded return. Poisoning does not itself close the native handle or cancel an already in-flight opposite-direction transport call; the pipe/session owner must perform teardown after observing channel failure.

## Regression coverage

- Partial outbound frame followed by transport exception; verify subsequent send and receive are rejected without further transport calls.
- Partial inbound header followed by transport exception; verify subsequent receive and send are rejected without further transport calls.
- Complete frame with invalid JSON followed by a valid frame; verify the valid frame is not consumed after the channel is poisoned.
- Cancelled receive; verify buffered bytes remain untouched and the channel cannot be reused.
- Read and write deadlines expiring after a partial frame; verify poison state and no subsequent transport call.
- Existing partial read/write, EOF, oversize, duplicate-key, invalid UTF-8, strict schema, PID binding, handshake replay and timeout tests remain green.

## Verification

- `tests.test_windows_named_pipe`: 35/35 PASS.
- Python 3.12 `compileall -q src tests`: PASS.
- Full offline platform suite: 736 tests / 33.937s / OK / exit 0. Negative CLI test output for unsupported `payment` action is expected rejection evidence, not a test failure.
- No real Named Pipe server/client was created by this change. No service registration, ACL change, TPM access, credential access, or production service startup occurred.

## Remaining limits

- The channel poisoning state is an in-process Python contract, not a security boundary against malicious same-process code.
- Native overlapped I/O transport, cancellation/CancelIoEx lifecycle, handle teardown, peer identity binding over the actual connected pipe, real Guardian/Gateway processes, service SID token validation, durable handshake replay and production SCM integration remain separate OPEN items.
- H2-C remains FAIL / OPEN; this is a fail-closed protocol hardening increment, not production acceptance.
