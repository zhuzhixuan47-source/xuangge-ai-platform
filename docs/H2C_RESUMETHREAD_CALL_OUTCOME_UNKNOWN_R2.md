# H2-C ResumeThread Call Outcome Unknown Fence R2

Date: 2026-12-22
Owner: General Manager (Chat 11)
Independent auditor: Chat 5 (read-only)

## R2 integration coverage

R1 added the native-call ambiguity marker and launcher-level tests. R2 adds a Host → Adapter → Launcher lifecycle regression test:
- Inject ResumeThread call interruption and set `resume_outcome_unknown` on the native process record.
- Verify exactly one ResumeThread attempt is observed.
- Verify Host rollback terminates the Job and retires its records cleanly when all cleanup succeeds; the Host snapshot is empty (no quarantine leak).
- Verify a later public quarantine cleanup is a no-op and does not issue another ResumeThread call.

This confirms that an ambiguous ResumeThread result is not retried, while the independent Job cleanup path can safely complete.

## Verification

- Windows Gateway Host Adapter suite: 61/61 PASS (includes the new Host integration test).
- Python 3.12 compileall for src/tests/tools/probes: PASS.
- The previous R1 full offline suite result remains 858/858 PASS at the R1 code/test state. R2 full offline suite was NOT RUN to conserve Desktop Commander usage; do not carry forward the R1 full-suite result as R2 evidence.

## Archive

`backups/h2c_resumethread_call_outcome_unknown_r2_20261222.zip` (3 entries; CRC and SHA-256 recorded at handoff).

## Limits

Fake/injected APIs only; not production Win32, Guardian, or SCM acceptance. No service activation, Guardian registration, SCM/ACL/TPM/system configuration changes, real tool execution, or trading. H2-C overall remains FAIL / OPEN.

## Read-only audit handoff

Chat 5: verify ZIP/member hashes and CRC; inspect the new Host integration test and confirm no duplicate ResumeThread call, successful Job cleanup, and empty Host snapshot; independently run the archive target Adapter suite and compileall. Full offline suite is NOT TESTED for R2. Do not modify source, tests, or archive.
