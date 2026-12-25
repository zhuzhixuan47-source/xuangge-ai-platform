# M-01 Pipe Registry Fairness r1

## Scope

This increment addresses the Chat 5 Pipe Resource Acquisition r3 audit follow-up: a bounded maintenance pass previously selected the first N registry entries on every call. If those entries remained permanently pending, later entries could be starved indefinitely when registry size exceeded `max_operations`.

## Change

- Serialize maintenance passes with a dedicated lock so concurrent callers cannot process the same round-robin batch concurrently.
- Select at most `max_operations` entries, rotate those entries to the end of the insertion-ordered registry before invoking callbacks, and then perform the existing nonblocking drain / confirmed Event close / token release sequence.
- Failed or still-pending entries remain strongly referenced, but no longer monopolize the front of the queue.
- The per-pass upper bound remains 1..256 operations.

## Verification

- New deterministic test holds the first two operations pending, uses a batch size of two, and confirms the third operation is reached and reclaimed on the next pass.
- Resource acquisition tests: 10/10 PASS.
- Full offline suite: 384/384 PASS.
- `compileall src tests`: PASS.

## Limits

This is an in-process fairness improvement only. It does not create a background maintenance worker, durable registry, independent Guardian, cross-process recovery, or real Win32/SCM validation.
