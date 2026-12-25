from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, ClassVar


class ResourceAcquisitionError(RuntimeError):
    """Base error for explicit native-resource ownership failures."""


class ResourceAcquisition:
    """Single-owner token for a stable resource bundle."""
    def __init__(self, resource: Any, owner: str):
        if not isinstance(owner, str) or not owner:
            raise ValueError("resource owner must be non-empty")
        self._resource = resource
        self._owner = owner
        self._released = False
        self._lock = threading.Lock()

    @property
    def resource(self):
        return self._resource

    @property
    def owner(self):
        with self._lock:
            return self._owner

    @property
    def released(self):
        with self._lock:
            return self._released

    def transfer(self, expected: str, new: str) -> None:
        if not isinstance(new, str) or not new:
            raise ValueError("new resource owner must be non-empty")
        with self._lock:
            if self._released or self._owner != expected:
                raise ResourceAcquisitionError("resource ownership transfer rejected")
            self._owner = new

    def release(self, expected: str) -> None:
        with self._lock:
            if self._released or self._owner != expected:
                raise ResourceAcquisitionError("resource release rejected")
            self._released = True


@dataclass
class PipeResourceBundle:
    """Stable strong-reference root for one Pipe handle lifecycle."""
    pipe_handle: int
    api: Any
    logical_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    generation: int = 1
    state: str = "created"
    active_operations: set[str] = field(default_factory=set)
    unresolved_operations: dict[str, "OverlappedOperationBundle"] = field(default_factory=dict)
    acquisition: ResourceAcquisition | None = None
    _lifecycle_lock: Any = field(default_factory=threading.RLock, repr=False, compare=False)
    _close_requested: bool = field(default=False, init=False, repr=False, compare=False)
    _native_close_in_progress: bool = field(default=False, init=False, repr=False, compare=False)

    _IDENTITY_FIELDS: ClassVar[frozenset[str]] = frozenset({"pipe_handle", "api", "logical_id", "generation", "acquisition"})

    def __setattr__(self, name, value):
        if name in self._IDENTITY_FIELDS and name in self.__dict__:
            raise AttributeError(f"Pipe resource identity field {name} is immutable")
        object.__setattr__(self, name, value)

    def __post_init__(self):
        if isinstance(self.pipe_handle, bool) or not isinstance(self.pipe_handle, int) or self.pipe_handle <= 0:
            raise ValueError("invalid Pipe handle")
        if self.acquisition is None:
            object.__setattr__(self, "acquisition", ResourceAcquisition(self, "connection"))
        elif self.acquisition.resource is not self:
            raise ResourceAcquisitionError("Pipe acquisition resource mismatch")

    def register_operation(self, operation_id: str) -> None:
        with self._lifecycle_lock:
            if self._close_requested or self.state == "closed":
                raise ResourceAcquisitionError("Pipe is closing; new OVERLAPPED operations are rejected")
            if operation_id in self.active_operations:
                raise ResourceAcquisitionError("duplicate active Pipe operation")
            self.active_operations.add(operation_id)

    def release_operation(self, operation_id: str) -> None:
        with self._lifecycle_lock:
            self.active_operations.discard(operation_id)

    def register_unresolved(self, operation: "OverlappedOperationBundle") -> None:
        with self._lifecycle_lock:
            if operation.pipe is not self:
                raise ResourceAcquisitionError("unresolved operation belongs to another Pipe")
            self.unresolved_operations[operation.operation_id] = operation

    def remove_unresolved(self, operation_id: str) -> None:
        with self._lifecycle_lock:
            self.unresolved_operations.pop(operation_id, None)
            self.active_operations.discard(operation_id)

    def request_close(self) -> bool:
        """Atomically fence new operations and report whether current work is quiescent."""
        with self._lifecycle_lock:
            self._close_requested = True
            return not self.active_operations and not self.unresolved_operations

    def is_quiescent(self) -> bool:
        with self._lifecycle_lock:
            return not self.active_operations and not self.unresolved_operations

    def begin_native_close(self) -> bool:
        """Claim the single native CloseHandle attempt after the Pipe is quiescent."""
        with self._lifecycle_lock:
            if (not self._close_requested or self.state in {"closed", "close_outcome_unknown"}
                    or self._native_close_in_progress
                    or self.active_operations or self.unresolved_operations):
                return False
            self._native_close_in_progress = True
            return True

    def finish_native_close(self, success: bool) -> None:
        """Retire the close claim; a confirmed native close is irreversible."""
        if success is not True and success is not False:
            raise ResourceAcquisitionError("native close result must be boolean")
        with self._lifecycle_lock:
            if not self._native_close_in_progress:
                raise ResourceAcquisitionError("native close claim is not held")
            self._native_close_in_progress = False
            if success:
                self.state = "closed"

    def mark_native_close_unknown(self) -> None:
        """Permanently quarantine a close whose native side effect is uncertain."""
        with self._lifecycle_lock:
            if not self._native_close_in_progress:
                raise ResourceAcquisitionError("native close claim is not held")
            self._native_close_in_progress = False
            self.state = "close_outcome_unknown"

    def mark_closed(self) -> None:
        with self._lifecycle_lock:
            if not self._close_requested or self.active_operations or self.unresolved_operations:
                raise ResourceAcquisitionError("Pipe cannot be marked closed before fenced operations drain")
            self.state = "closed"


@dataclass
class OverlappedOperationBundle:
    """Kernel-referenced OVERLAPPED + Event + buffer retained as one unit."""
    pipe: PipeResourceBundle
    event_handle: int
    overlapped: Any
    buffer: Any
    operation: str
    operation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    state: str = "created"
    kernel_submitted: bool = False
    last_error: int = 0
    event_closed: bool = False
    acquisition: ResourceAcquisition | None = None

    _IDENTITY_FIELDS: ClassVar[frozenset[str]] = frozenset({"pipe", "event_handle", "overlapped", "buffer", "operation", "operation_id", "acquisition"})

    def __setattr__(self, name, value):
        if name in self._IDENTITY_FIELDS and name in self.__dict__:
            raise AttributeError(f"OVERLAPPED resource identity field {name} is immutable")
        object.__setattr__(self, name, value)

    def __post_init__(self):
        if isinstance(self.event_handle, bool) or not isinstance(self.event_handle, int) or self.event_handle <= 0:
            raise ValueError("invalid OVERLAPPED Event handle")
        if self.operation not in {"connect", "read", "write"}:
            raise ValueError("invalid OVERLAPPED operation kind")
        if self.acquisition is None:
            object.__setattr__(self, "acquisition", ResourceAcquisition(self, "transport"))
        elif self.acquisition.resource is not self:
            raise ResourceAcquisitionError("OVERLAPPED acquisition resource mismatch")
        self.pipe.register_operation(self.operation_id)

    def mark_terminal(self, state: str, error: int = 0) -> None:
        if state not in {"completion_observed", "drained"}:
            raise ValueError("invalid terminal OVERLAPPED state")
        # Kernel completion alone does not retire the parent Pipe lease.
        # Keep the operation active until its Event is closed and the bundle
        # is released, so concurrent teardown cannot cross that handoff.
        self.state = state
        self.kernel_submitted = False
        self.last_error = int(error)

    def mark_event_closed(self) -> None:
        self.event_closed = True

    def quarantine(self, owner: str = "adapter") -> None:
        # Quarantine is an ownership/retention condition, not a kernel
        # completion state. Preserve an already observed terminal state so a
        # maintenance pass can retry Event close without losing that evidence.
        if self.state not in {"completion_observed", "drained"}:
            self.state = "quarantined"
        self.last_error = int(self.last_error)
        self.pipe.register_unresolved(self)
        if self.acquisition and not self.acquisition.released and self.acquisition.owner != owner:
            self.acquisition.transfer(self.acquisition.owner, owner)


class PartialPipeAcquisitionError(ResourceAcquisitionError):
    def __init__(self, message: str, acquisition: ResourceAcquisition, bundle: Any):
        super().__init__(message)
        self.acquisition = acquisition
        self.bundle = bundle


@dataclass
class PartialOperationRetention:
    """Preallocated strong-reference root for resources acquired before bundle construction."""
    pipe: PipeResourceBundle
    api: Any
    buffer: Any
    operation: str
    event_handle: int = 0
    overlapped: Any = None
    retention_id: str = field(default_factory=lambda: uuid.uuid4().hex)


class ResourceQuarantineRegistry:
    """Adapter-owned strong-reference registry with bounded maintenance retries."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._maintenance_lock = threading.Lock()
        self._operations: dict[str, OverlappedOperationBundle] = {}
        self._partial_operations: dict[str, PartialOperationRetention] = {}

    def register(self, operation: OverlappedOperationBundle) -> None:
        if not isinstance(operation, OverlappedOperationBundle):
            raise TypeError("only typed OVERLAPPED bundles may enter quarantine")
        operation.quarantine("adapter")
        with self._lock:
            existing = self._operations.get(operation.operation_id)
            if existing is not None and existing is not operation:
                raise ResourceAcquisitionError("quarantine operation ID collision")
            self._operations[operation.operation_id] = operation

    def register_partial(self, retention: PartialOperationRetention) -> None:
        if not isinstance(retention, PartialOperationRetention):
            raise TypeError("only preallocated partial retention records may be registered")
        with self._lock:
            if retention.retention_id in self._partial_operations:
                raise ResourceAcquisitionError("partial retention ID collision")
            retention.pipe.register_operation(retention.retention_id)
            self._partial_operations[retention.retention_id] = retention

    def discard_partial(self, retention_id: str) -> bool:
        # Serialize retirement with maintenance CloseHandle. Otherwise a caller
        # could release the parent Pipe reservation while retry_partial_pending
        # is still closing the retained Event on another thread.
        with self._maintenance_lock:
            with self._lock:
                item = self._partial_operations.pop(retention_id, None)
            if item is not None:
                item.pipe.release_operation(retention_id)
                return True
            return False

    def partial_snapshot(self) -> tuple[PartialOperationRetention, ...]:
        with self._lock:
            return tuple(self._partial_operations.values())

    def retry_partial_pending(self, *, max_operations: int = 32) -> int:
        """Retry close only for pre-submission partials; retain refs unless close is confirmed."""
        if type(max_operations) is not int or not 1 <= max_operations <= 256:
            raise ValueError("max_operations must be 1..256")
        with self._maintenance_lock:
            with self._lock:
                keys = list(self._partial_operations.keys())[:max_operations]
                selected = []
                for key in keys:
                    item = self._partial_operations.pop(key, None)
                    if item is not None:
                        selected.append((key, item))
                        self._partial_operations[key] = item
            for key, item in selected:
                if not item.event_handle:
                    continue
                try:
                    if item.api.close_handle(item.event_handle) is True:
                        with self._lock:
                            removed = self._partial_operations.pop(key, None)
                        if removed is not None:
                            removed.pipe.release_operation(key)
                except Exception:
                    continue
        return len(self.partial_snapshot())

    def snapshot(self) -> tuple[OverlappedOperationBundle, ...]:
        with self._lock:
            return tuple(self._operations.values())

    def for_pipe(self, pipe_handle: int) -> tuple[Any, ...]:
        """Return every retained operation root, including pre-bundle partials."""
        with self._lock:
            typed = tuple(item for item in self._operations.values()
                          if item.pipe.pipe_handle == pipe_handle)
            partial = tuple(item for item in self._partial_operations.values()
                            if item.pipe.pipe_handle == pipe_handle)
            return typed + partial

    def retry_pending(self, drain: Any, close_event: Any, *, max_operations: int = 32) -> int:
        """Retry a bounded, round-robin batch; callbacks must be nonblocking."""
        if type(max_operations) is not int or not 1 <= max_operations <= 256:
            raise ValueError("max_operations must be 1..256")
        # Serialize maintenance passes and rotate the selected entries before
        # callbacks run. A permanently pending early entry therefore cannot
        # starve later operations when the per-pass budget is smaller than the
        # registry. Reinsertions preserve strong references and stable IDs.
        with self._maintenance_lock:
            with self._lock:
                selected_keys = list(self._operations.keys())[:max_operations]
                pending = []
                for key in selected_keys:
                    item = self._operations.pop(key, None)
                    if item is not None:
                        pending.append(item)
                        self._operations[key] = item
            for item in pending:
                if item.state not in {"completion_observed", "drained"}:
                    try:
                        if drain(item) is not True:
                            continue
                    except Exception:
                        continue
                if not item.event_closed:
                    try:
                        if close_event(item) is not True:
                            continue
                        item.mark_event_closed()
                    except Exception:
                        continue
                self.discard_confirmed(item.operation_id)
        return len(self.snapshot())

    def discard_confirmed(self, operation_id: str) -> bool:
        with self._lock:
            item = self._operations.get(operation_id)
            if item is None:
                return True
            if item.state not in {"completion_observed", "drained"} or not item.event_closed:
                return False
            token = item.acquisition
            if token is not None and not token.released:
                try:
                    token.release(token.owner)
                except Exception:
                    return False
            self._operations.pop(operation_id, None)
            item.pipe.remove_unresolved(operation_id)
            return True
