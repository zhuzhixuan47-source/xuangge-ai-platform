# TaskStore concurrency and durability

TaskStore stores a JSON snapshot using a same-directory temporary file, flush + fsync, and atomic `os.replace`.

All public reads and read-modify-write operations are serialized by a per-canonical-path process-local reentrant lock and an OS file lock on a sibling `.lock` file. Windows uses a one-byte `msvcrt.locking` range lock; platforms with `fcntl` use `flock`. The lock is held across load, validation, mutation, and atomic replacement, preventing lost updates between threads, separate TaskStore instances, and cooperating processes.

The lock file is coordination metadata and must remain in the same protected directory as the task file. All writers must use TaskStore; direct edits or tools that ignore the lock are outside this guarantee. On Windows, atomic replacement retries a small bounded number of times for transient access/sharing violations (for example, a short-lived scanner handle); a persistent failure still aborts the write and preserves the prior snapshot. If the lock cannot be acquired, the operation fails closed rather than writing without coordination.

The JSON file remains a single-host local store, not a distributed database. Network shares and multi-machine writers are not supported.

