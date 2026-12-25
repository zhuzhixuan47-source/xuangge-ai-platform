"""Canonical, secret-free fingerprints for offline gateway policy configuration."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cost_guard import CostPolicy, PriceSnapshot
from .offline_model_gateway import GatewayPolicy

FINGERPRINT_SCHEMA_VERSION = 1
LEDGER_SCHEMA_VERSION = 2


def build_policy_fingerprint(
    cost_policy: CostPolicy,
    gateway_policy: GatewayPolicy,
    price: PriceSnapshot,
    ledger_database: str | Path,
    *,
    ledger_schema_version: int = LEDGER_SCHEMA_VERSION,
    utc_window: str = "UTC-calendar-day",
) -> str:
    """Return a stable digest; raw database path is included only in hashed payload."""
    if type(ledger_schema_version) is not int or ledger_schema_version < 1:
        raise ValueError("ledger_schema_version must be a positive integer")
    if utc_window != "UTC-calendar-day":
        raise ValueError("unsupported accounting window")
    ledger_identity = str(Path(ledger_database).expanduser().resolve()).casefold()
    payload: dict[str, Any] = {
        "fingerprint_schema_version": FINGERPRINT_SCHEMA_VERSION,
        "ledger_schema_version": ledger_schema_version,
        "ledger_identity": ledger_identity,
        "utc_window": utc_window,
        "cost_policy": {
            "per_request_usd": str(cost_policy.per_request_usd),
            "daily_usd": str(cost_policy.daily_usd),
            "monthly_usd": str(cost_policy.monthly_usd),
            "max_price_age_days": cost_policy.max_price_age_days,
        },
        "gateway_policy": {
            "max_requests": gateway_policy.max_requests,
            "max_concurrent_requests": gateway_policy.max_concurrent_requests,
            "max_prompt_chars": gateway_policy.max_prompt_chars,
        },
        "price_fingerprint": price.fingerprint(),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class PolicyConfigurationMismatch(RuntimeError):
    """The ledger is already bound to a different budget configuration."""


def bind_policy_fingerprint(
    ledger_database: str | Path,
    fingerprint: str,
    *,
    now: datetime | None = None,
) -> None:
    """Bind one ledger to one policy; changed limits fail closed until reviewed."""
    if not isinstance(fingerprint, str) or len(fingerprint) != 64:
        raise ValueError("fingerprint must be a SHA-256 hex digest")
    try:
        int(fingerprint, 16)
    except ValueError as exc:
        raise ValueError("fingerprint must be hexadecimal") from exc
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        raise ValueError("binding timestamp must be timezone-aware")
    with closing(sqlite3.connect(str(ledger_database), isolation_level=None)) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS gateway_policy_binding (
                singleton_id INTEGER PRIMARY KEY CHECK(singleton_id = 1),
                fingerprint TEXT NOT NULL,
                bound_at TEXT NOT NULL
            )
        """)
        db.execute(
            "INSERT OR IGNORE INTO gateway_policy_binding(singleton_id, fingerprint, bound_at) VALUES (1, ?, ?)",
            (fingerprint, stamp.astimezone(timezone.utc).isoformat()),
        )
        row = db.execute(
            "SELECT fingerprint FROM gateway_policy_binding WHERE singleton_id=1"
        ).fetchone()
        if row is None or row[0] != fingerprint:
            raise PolicyConfigurationMismatch(
                "ledger is bound to a different policy fingerprint; refusing to reuse it"
            )
