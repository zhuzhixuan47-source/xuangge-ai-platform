"""Credential-store contract and fail-closed default.

No OS credential API is called from this module. A real backend requires a
separate implementation and explicit activation decision.
"""
from __future__ import annotations

import re
from typing import Protocol


_NAME_RE = re.compile(r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$")
MAX_CREDENTIAL_NAME_CHARS = 96
MAX_SECRET_CHARS = 16_384


class CredentialStoreDisabledError(RuntimeError):
    """Raised when secret access is not explicitly enabled."""


class CredentialStore(Protocol):
    """Minimal secret-store contract.

    Implementations must be scoped to the current approved OS identity, must
    never log or return secrets through diagnostics, and must fail closed when
    the backing store is unavailable.
    """

    def get(self, name: str) -> str:
        """Retrieve a secret from an approved OS-backed store."""
        ...

    def set(self, name: str, secret: str) -> None:
        """Store a secret in an approved OS-backed store."""
        ...

    def delete(self, name: str) -> None:
        """Delete a secret from an approved OS-backed store."""
        ...


def validate_credential_name(name: str) -> str:
    """Validate a stable logical key name without echoing caller input."""
    if (
        not isinstance(name, str)
        or not name
        or len(name) > MAX_CREDENTIAL_NAME_CHARS
        or not name.isascii()
        or _NAME_RE.fullmatch(name) is None
    ):
        raise ValueError("credential name is invalid")
    return name


def validate_secret_value(secret: str) -> str:
    """Validate secret shape; never include secret material in exceptions."""
    if (
        not isinstance(secret, str)
        or not secret
        or len(secret) > MAX_SECRET_CHARS
        or "\x00" in secret
        or not secret.strip()
    ):
        raise ValueError("credential value is invalid")
    return secret


class DisabledCredentialStore:
    """Fail-closed placeholder used until explicit implementation approval."""

    def get(self, name: str) -> str:
        validate_credential_name(name)
        raise CredentialStoreDisabledError(
            "Credential access is disabled in this phase"
        )

    def set(self, name: str, secret: str) -> None:
        validate_credential_name(name)
        validate_secret_value(secret)
        raise CredentialStoreDisabledError(
            "Credential storage is disabled in this phase"
        )

    def delete(self, name: str) -> None:
        validate_credential_name(name)
        raise CredentialStoreDisabledError(
            "Credential management is disabled in this phase"
        )
