"""Bind the TPM/SQLite owner-generation coordinator to the owner thread.

Only dependency composition lives here. TPM transport, Windows Mutex,
process observation and the owner store remain explicit injected dependencies.
This module does not provision TPM state or create production services.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .guardian_owner_fence import GuardianOwnerThreadFence


def build_tpm_guardian_owner_fence(
    *,
    acquire_guard: Callable[[], Any],
    coordinator_factory: Callable[[Any], Any],
    identity_provider: Callable[[], Mapping[str, Any]],
    owner_store: Any,
    command_timeout: float = 5.0,
    shutdown_timeout: float = 5.0,
) -> GuardianOwnerThreadFence:
    """Compose TpmOwnerGenerationCoordinator with GuardianOwnerThreadFence.

    coordinator_factory is invoked on the dedicated owner thread and receives
    the exact guard proxy used by GuardianOwnerThread. It must construct the
    existing coordinator with that guard, a provisioned TPM backend, the
    persistent GuardianOwnerStore, and a trusted ProcessInstanceObserver.

    identity_provider is invoked on the owner thread and must return exactly
    owner_instance_id, guardian_instance_id, pid and process_creation_filetime.

    owner_store.mark_release_intent is called on that same owner thread before
    the underlying Windows Mutex guard may be released.
    """
    if not callable(coordinator_factory):
        raise TypeError("coordinator_factory must be callable")
    if not callable(identity_provider):
        raise TypeError("identity_provider must be callable")
    mark_release = getattr(owner_store, "mark_release_intent", None)
    if not callable(mark_release):
        raise TypeError("owner_store must implement mark_release_intent")

    def acquire_generation_on_owner_thread(guard: Any) -> Any:
        identity = identity_provider()
        if not isinstance(identity, Mapping):
            raise TypeError("identity_provider must return a mapping")
        required = {
            "owner_instance_id",
            "guardian_instance_id",
            "pid",
            "process_creation_filetime",
        }
        if set(identity) != required:
            raise ValueError("identity_provider must return exactly the four required process identity fields")
        coordinator = coordinator_factory(guard)
        acquire_generation = getattr(coordinator, "acquire_generation", None)
        if not callable(acquire_generation):
            raise TypeError("coordinator must implement acquire_generation")
        return acquire_generation(**dict(identity))

    def persist_release_intent_on_owner_thread(result: Any) -> None:
        record = getattr(result, "record", None)
        generation = getattr(record, "owner_generation", None)
        owner_instance_id = getattr(record, "owner_instance_id", None)
        if type(generation) is not int or generation < 1:
            raise ValueError("generation result lacks a valid owner_generation")
        if not isinstance(owner_instance_id, str) or len(owner_instance_id) != 32:
            raise ValueError("generation result lacks a valid owner_instance_id")
        mark_release(owner_generation=generation, owner_instance_id=owner_instance_id)

    return GuardianOwnerThreadFence(
        acquire_guard=acquire_guard,
        acquire_generation=acquire_generation_on_owner_thread,
        mark_release_intent=persist_release_intent_on_owner_thread,
        command_timeout=command_timeout,
        shutdown_timeout=shutdown_timeout,
    )
