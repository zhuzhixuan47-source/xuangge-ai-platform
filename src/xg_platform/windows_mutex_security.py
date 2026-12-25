"""Fail-closed security descriptor policy for the Guardian Global mutex."""
from __future__ import annotations

from dataclasses import dataclass

from .windows_service_identity import (
    GUARDIAN_MUTEX_ACCESS, build_guardian_mutex_sddl, validate_service_sid,
)

# Kept as a reference constant only; production creation must not request it.
MUTEX_ALL_ACCESS = 0x001F0001


class MutexSecurityPolicyError(ValueError):
    """The service SID or generated mutex DACL is not an accepted policy."""


@dataclass(frozen=True)
class GuardianMutexSecurityPolicy:
    service_sid: str
    sddl: str
    desired_access: int


def build_guardian_mutex_security_policy(service_sid: str) -> GuardianMutexSecurityPolicy:
    try:
        sid = validate_service_sid(service_sid).upper()
        sddl = build_guardian_mutex_sddl(sid)
    except Exception as exc:
        raise MutexSecurityPolicyError("canonical NT SERVICE SID is required") from exc
    return GuardianMutexSecurityPolicy(sid, sddl, GUARDIAN_MUTEX_ACCESS)


def validate_guardian_mutex_security_policy(policy: GuardianMutexSecurityPolicy) -> None:
    if not isinstance(policy, GuardianMutexSecurityPolicy):
        raise MutexSecurityPolicyError("typed Guardian mutex security policy is required")
    expected = build_guardian_mutex_security_policy(policy.service_sid)
    if policy != expected:
        raise MutexSecurityPolicyError("Guardian mutex security policy fields were altered")
