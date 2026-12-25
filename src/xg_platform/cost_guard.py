"""Offline cost reservation and accounting gate; no network or credential access."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class PriceSnapshot:
    model: str
    input_usd_per_million: Decimal
    output_usd_per_million: Decimal
    version: str
    source_url: str
    verified_at: str

    def __post_init__(self) -> None:
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("model is required")
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("price version is required")
        if not isinstance(self.source_url, str) or not self.source_url.startswith("https://"):
            raise ValueError("price source must be an HTTPS URL")
        if not isinstance(self.verified_at, str) or not self.verified_at.strip():
            raise ValueError("price verification timestamp is required")
        try:
            datetime.fromisoformat(self.verified_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("verified_at must be an ISO date or timestamp") from exc
        for value in (self.input_usd_per_million, self.output_usd_per_million):
            if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
                raise ValueError("token prices must be finite non-negative Decimals")

    def fingerprint(self) -> str:
        payload = {
            "model": self.model,
            "input_usd_per_million": str(self.input_usd_per_million),
            "output_usd_per_million": str(self.output_usd_per_million),
            "version": self.version,
            "source_url": self.source_url,
            "verified_at": self.verified_at,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class CostPolicy:
    per_request_usd: Decimal
    daily_usd: Decimal
    monthly_usd: Decimal
    max_price_age_days: int = 30

    def __post_init__(self) -> None:
        for value in (self.per_request_usd, self.daily_usd, self.monthly_usd):
            if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
                raise ValueError("all USD budget limits must be positive finite Decimals")
        if type(self.max_price_age_days) is not int or not 0 <= self.max_price_age_days <= 365:
            raise ValueError("max_price_age_days must be an integer from 0 to 365")


def _cost(price: PriceSnapshot, input_tokens: int, output_tokens: int) -> Decimal:
    if type(input_tokens) is not int or type(output_tokens) is not int:
        raise ValueError("token usage must be integer counts")
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("token usage cannot be negative")
    return (
        price.input_usd_per_million * input_tokens
        + price.output_usd_per_million * output_tokens
    ) / Decimal(1_000_000)


class CostBudgetExceeded(RuntimeError):
    pass


class DuplicateRequestError(RuntimeError):
    """An idempotency key has already been reserved or processed."""
    pass


class CostLedger:
    """SQLite persistent ledger; reservations count against daily/monthly caps."""

    def __init__(self, database: str | Path, policy: CostPolicy):
        self.database = str(database)
        self.policy = policy
        self._lock = threading.RLock()
        with closing(self._connect()) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS cost_entries (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    model TEXT NOT NULL,
                    price_version TEXT NOT NULL,
                    reserved_usd TEXT NOT NULL,
                    charged_usd TEXT NOT NULL DEFAULT '0',
                    input_tokens INTEGER,
                    output_tokens INTEGER,
                    status TEXT NOT NULL,
                    price_fingerprint TEXT,
                    idempotency_key TEXT
                )
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(cost_entries)")}
            if "price_fingerprint" not in columns:
                db.execute("ALTER TABLE cost_entries ADD COLUMN price_fingerprint TEXT")
            if "idempotency_key" not in columns:
                db.execute("ALTER TABLE cost_entries ADD COLUMN idempotency_key TEXT")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_cost_entries_idempotency ON cost_entries(idempotency_key) WHERE idempotency_key IS NOT NULL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS gateway_request_usage (
                    utc_day TEXT PRIMARY KEY,
                    request_count INTEGER NOT NULL CHECK(request_count >= 0)
                )
            """)

    def _connect(self):
        db = sqlite3.connect(self.database, timeout=15, isolation_level=None)
        db.execute("PRAGMA busy_timeout=15000")
        return db

    @staticmethod
    def _periods(now: datetime) -> tuple[str, str]:
        utc = now.astimezone(timezone.utc)
        return utc.strftime("%Y-%m-%d"), utc.strftime("%Y-%m")

    def consume_request_slot(self, *, limit: int, now: datetime | None = None) -> int:
        """Atomically consume one persistent request slot in the UTC-day window."""
        if type(limit) is not int or not 1 <= limit <= 10_000:
            raise ValueError("request limit must be an integer from 1 to 10000")
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        day, _ = self._periods(stamp)
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT request_count FROM gateway_request_usage WHERE utc_day=?", (day,)
                ).fetchone()
                used = int(row[0]) if row else 0
                if used >= limit:
                    raise CostBudgetExceeded("persistent daily request-count limit exceeded")
                db.execute(
                    """INSERT INTO gateway_request_usage(utc_day, request_count) VALUES (?, 1)
                    ON CONFLICT(utc_day) DO UPDATE SET request_count=request_count+1""",
                    (day,),
                )
                db.execute("COMMIT")
                return used + 1
            except Exception:
                db.execute("ROLLBACK")
                raise

    def request_usage(self, *, now: datetime | None = None) -> int:
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        day, _ = self._periods(stamp)
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT request_count FROM gateway_request_usage WHERE utc_day=?", (day,)
            ).fetchone()
        return int(row[0]) if row else 0

    def _validate_price_age(self, price: PriceSnapshot, now: datetime) -> None:
        verified = datetime.fromisoformat(price.verified_at.replace("Z", "+00:00"))
        if verified.tzinfo is None:
            verified = verified.replace(tzinfo=timezone.utc)
        age_days = (now.astimezone(timezone.utc) - verified.astimezone(timezone.utc)).total_seconds() / 86400
        if age_days < 0:
            raise ValueError("price snapshot verification time is in the future")
        if age_days > self.policy.max_price_age_days:
            raise ValueError("price snapshot is stale; refresh official pricing before use")

    def reserve(
        self, price: PriceSnapshot, *, max_input_tokens: int,
        max_output_tokens: int, now: datetime | None = None,
        idempotency_key: str | None = None,
    ) -> str:
        if idempotency_key is not None:
            if (not isinstance(idempotency_key, str) or not idempotency_key.strip()
                    or len(idempotency_key) > 128):
                raise ValueError("idempotency_key must be a non-empty string up to 128 characters")
            idempotency_key = idempotency_key.strip()
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        self._validate_price_age(price, stamp)
        reserve_amount = _cost(price, max_input_tokens, max_output_tokens)
        if reserve_amount > self.policy.per_request_usd:
            raise CostBudgetExceeded("per-request hard limit exceeded")
        day, month = self._periods(stamp)
        request_id = str(uuid.uuid4())
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                rows = db.execute(
                    "SELECT created_at, reserved_usd, charged_usd, status FROM cost_entries"
                ).fetchall()
                daily = Decimal("0")
                monthly = Decimal("0")
                for created, reserved, charged, status in rows:
                    row_day, row_month = self._periods(datetime.fromisoformat(created))
                    amount = Decimal(charged) if status == "settled" else (
                        Decimal(reserved) if status == "reserved" else Decimal("0")
                    )
                    if row_day == day:
                        daily += amount
                    if row_month == month:
                        monthly += amount
                if daily + reserve_amount > self.policy.daily_usd:
                    raise CostBudgetExceeded("daily hard limit exceeded")
                if monthly + reserve_amount > self.policy.monthly_usd:
                    raise CostBudgetExceeded("monthly hard limit exceeded")
                db.execute(
                    """INSERT INTO cost_entries
                    (id, created_at, model, price_version, reserved_usd, status, price_fingerprint, idempotency_key)
                    VALUES (?, ?, ?, ?, ?, 'reserved', ?, ?)""",
                    (request_id, stamp.isoformat(), price.model, price.version,
                     str(reserve_amount), price.fingerprint(), idempotency_key),
                )
                db.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                db.execute("ROLLBACK")
                if idempotency_key is not None:
                    raise DuplicateRequestError("idempotency key has already been used") from None
                raise
            except Exception:
                db.execute("ROLLBACK")
                raise
        return request_id

    def settle(self, request_id: str, price: PriceSnapshot, *,
               input_tokens: int, output_tokens: int) -> Decimal:
        actual = _cost(price, input_tokens, output_tokens)
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT reserved_usd, status, price_fingerprint FROM cost_entries WHERE id=?",
                    (request_id,),
                ).fetchone()
                if row is None or row[1] != "reserved":
                    raise ValueError("unknown or non-reserved request")
                reserved, _, fingerprint = row
                if fingerprint is None or fingerprint != price.fingerprint():
                    raise ValueError("price snapshot does not match reservation")
                if actual > Decimal(reserved):
                    raise CostBudgetExceeded("actual usage exceeded reserved maximum")
                db.execute(
                    """UPDATE cost_entries SET charged_usd=?, input_tokens=?,
                    output_tokens=?, status='settled' WHERE id=?""",
                    (str(actual), input_tokens, output_tokens, request_id),
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return actual

    def release(self, request_id: str, *, confirmed_not_sent: bool = False) -> None:
        if confirmed_not_sent is not True:
            raise PermissionError("release requires confirmed_not_sent=True")
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cursor = db.execute(
                    "UPDATE cost_entries SET status='released', reserved_usd='0' "
                    "WHERE id=? AND status='reserved'", (request_id,)
                )
                if cursor.rowcount != 1:
                    raise ValueError("unknown or non-reserved request")
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

    def pending(self) -> list[dict[str, str]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT id, created_at, model, price_version, reserved_usd "
                "FROM cost_entries WHERE status='reserved' ORDER BY created_at"
            ).fetchall()
        return [
            {"id": row[0], "created_at": row[1], "model": row[2],
             "price_version": row[3], "reserved_usd": row[4]}
            for row in rows
        ]

    def summary(self) -> dict[str, str | int]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT reserved_usd, charged_usd, status FROM cost_entries"
            ).fetchall()
        reserved = sum((Decimal(r[0]) for r in rows if r[2] == "reserved"), Decimal("0"))
        charged = sum((Decimal(r[1]) for r in rows if r[2] == "settled"), Decimal("0"))
        return {"reserved_usd": str(reserved), "charged_usd": str(charged),
                "entries": len(rows), "pending": sum(1 for r in rows if r[2] == "reserved")}
