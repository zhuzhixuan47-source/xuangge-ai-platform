"""Safe negative-path probe for live Windows Named Pipe security verification.

Creates one uniquely named, unconnected local test pipe with the pinned
Guardian candidate SID in its DACL, then verifies that the current interactive
process owner is rejected. It also checks FIRST_PIPE_INSTANCE collision
rejection. It never registers/starts a service or changes system security.
Run from the repository root with Python 3.12 on Windows.
"""
from __future__ import annotations

import os
import uuid

if os.name != "nt":
    raise SystemExit("This probe is Windows-only")

from xg_platform.windows_pipe_server_factory import (
    FILE_FLAG_FIRST_PIPE_INSTANCE,
    FILE_FLAG_OVERLAPPED,
    PIPE_ACCESS_DUPLEX,
    PIPE_READMODE_BYTE,
    PIPE_REJECT_REMOTE_CLIENTS,
    PIPE_TYPE_BYTE,
    PIPE_WAIT,
    PipeServerSecurityError,
    Win32PipeServerApi,
    build_pipe_server_security_policy,
)

GUARDIAN_SERVICE_SID_CANDIDATE = (
    "S-1-5-80-1799448623-2245321918-2586665950-187718447-2671723986"
)


def main() -> int:
    policy = build_pipe_server_security_policy(GUARDIAN_SERVICE_SID_CANDIDATE)
    api = Win32PipeServerApi()
    name = "\\\\.\\pipe\\XG_H2C_NATIVE_SECURITY_PROBE_" + uuid.uuid4().hex
    open_mode = (
        PIPE_ACCESS_DUPLEX
        | FILE_FLAG_OVERLAPPED
        | FILE_FLAG_FIRST_PIPE_INSTANCE
    )
    pipe_mode = (
        PIPE_TYPE_BYTE
        | PIPE_READMODE_BYTE
        | PIPE_WAIT
        | PIPE_REJECT_REMOTE_CLIENTS
    )
    handle = 0
    try:
        handle = api.create_named_pipe(
            name, open_mode, pipe_mode, 1, 4096, 4096, 0, policy.sddl
        )
        print("CREATE_NAMED_PIPEW=PASS")
        print("PIPE_REJECT_REMOTE_CLIENTS=SET")
        try:
            api._security_verifier.verify_live_security(handle, policy)
        except PipeServerSecurityError as exc:
            chain = []
            current = exc
            while current is not None:
                chain.append(str(current))
                current = current.__cause__
            if not any("pipe owner is not SYSTEM or the pinned service SID" in item for item in chain):
                raise RuntimeError("Live verifier rejected for a reason other than the expected untrusted owner") from exc
            print("GET_SECURITY_INFO_SE_FILE_OBJECT=PASS")
            print("EXACT_DACL_ACCEPTED_OWNER_ALLOWLIST_REJECTION=PASS")
        else:
            raise RuntimeError("Expected the interactive process owner to be rejected")

        try:
            api.create_named_pipe(
                name, open_mode, pipe_mode, 1, 4096, 4096, 0, policy.sddl
            )
        except PipeServerSecurityError as exc:
            if "winerror=5" not in str(exc):
                raise RuntimeError("Duplicate FIRST_PIPE_INSTANCE failed for an unexpected reason") from exc
            print("FIRST_PIPE_INSTANCE_DUPLICATE_REJECTION=PASS (ERROR_ACCESS_DENIED)")
        else:
            raise RuntimeError("Duplicate FIRST_PIPE_INSTANCE unexpectedly succeeded")
        return 0
    finally:
        if handle:
            api.close(handle)
            print("CLOSE_HANDLE=PASS")


if __name__ == "__main__":
    raise SystemExit(main())
