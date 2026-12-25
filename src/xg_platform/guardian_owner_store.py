"""SQLite persistence boundary for Guardian owner/TPM anchor metadata.

This module does not access a TPM, acquire a Windows Mutex, observe processes,
or issue an OS resource lease. A trusted outer owner-fence must perform those
checks before calling commit_new_owner().
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import closing
from typing import Callable
from dataclasses import dataclass
from pathlib import Path


class GuardianOwnerStoreError(RuntimeError):
    """Persistence failure; callers must not issue an owner lease."""


class GuardianOwnerCommitUncertain(GuardianOwnerStoreError):
    """SQLite COMMIT failed or its outcome cannot be proven to the caller."""


_MIGRATION_VERSION = 3
_MIGRATION_CHECKSUM_V1 = "17eaf7dcc97ec86fc071b5e2347e74d397a6379f489adb961376db26e55342d4"
_MIGRATION_V2_SPEC = (
    "guardian_anchor_binding: BEFORE UPDATE and BEFORE DELETE abort; "
    "guardian_owner_state CAS includes prior owner_instance_id"
)
_MIGRATION_V3_SPEC = (
    "guardian_owner_state/guardian_owner_instances: rename guardian_epoch to "
    "owner_generation without changing integer values; TPM NV remains authoritative"
)
# v1-v3 markers are frozen compatibility checksums. In particular, v3 was
# originally published from a descriptive string containing a naming typo.
# Keep its historical digest so existing databases remain readable; the
# corrected specification below is documentation, not a rewritten v3 hash.
_MIGRATION_V3_LEGACY_CHECKSUM = "4ee52f313daf0867bd943a46a6b6c2330701d6c5d192ed439b2a9556676e5df1"
_MIGRATION_CHECKSUMS = {
    1: _MIGRATION_CHECKSUM_V1,
    2: hashlib.sha256(_MIGRATION_V2_SPEC.encode("utf-8")).hexdigest(),
    3: _MIGRATION_V3_LEGACY_CHECKSUM,
}
# Future component migrations must hash a versioned canonical manifest of
# the exact ordered DDL/operations, not a prose description of intended work.
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX68 = re.compile(r"^[0-9a-f]{68}$")


@dataclass(frozen=True)
class AnchorBinding:
    tpm_identity_sha256: str
    nv_index_handle: int
    nv_name_hex: str
    nv_public_area_sha256: str
    nv_attributes_sha256: str
    provisioning_id: str

    def validate(self) -> None:
        if not _HEX64.fullmatch(self.tpm_identity_sha256):
            raise ValueError("tpm_identity_sha256 must be lowercase SHA-256")
        if type(self.nv_index_handle) is not int or not 0x01000000 <= self.nv_index_handle <= 0x01FFFFFF:
            raise ValueError("NV index handle is outside the owner-defined NV range")
        if not _HEX68.fullmatch(self.nv_name_hex) or not self.nv_name_hex.startswith("000b"):
            raise ValueError("NV Name must use TPM SHA-256 nameAlg (000b + 32-byte digest)")
        if not _HEX64.fullmatch(self.nv_public_area_sha256):
            raise ValueError("nv_public_area_sha256 must be lowercase SHA-256")
        if not _HEX64.fullmatch(self.nv_attributes_sha256):
            raise ValueError("nv_attributes_sha256 must be lowercase SHA-256")
        if not re.fullmatch(r"[0-9a-f]{32}", self.provisioning_id):
            raise ValueError("provisioning_id must be 32 lowercase hex characters")


@dataclass(frozen=True)
class OwnerRecord:
    owner_generation: int
    owner_instance_id: str | None
    guardian_instance_id: str | None
    pid: int | None
    process_creation_filetime: int | None
    state: str


class GuardianOwnerStore:
    """Transactional owner metadata store; TPM operations remain external."""

    def __init__(self, database: str | Path, *, busy_timeout_ms: int = 15000) -> None:
        if type(busy_timeout_ms) is not int or not 1 <= busy_timeout_ms <= 120000:
            raise ValueError("busy_timeout_ms out of range")
        self.database = str(database)
        self.busy_timeout_ms = busy_timeout_ms
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.database, timeout=self.busy_timeout_ms / 1000, isolation_level=None)
        db.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def _migrate(self) -> None:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute("""CREATE TABLE IF NOT EXISTS xg_schema_migrations (
                    component TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>0),
                    checksum TEXT NOT NULL CHECK(length(checksum)=64), applied_at TEXT NOT NULL,
                    PRIMARY KEY(component, version))""")
                db.execute("""CREATE TABLE IF NOT EXISTS guardian_anchor_binding (
                    singleton_id INTEGER PRIMARY KEY CHECK(singleton_id=1),
                    tpm_identity_sha256 TEXT NOT NULL CHECK(length(tpm_identity_sha256)=64),
                    nv_index_handle INTEGER NOT NULL CHECK(nv_index_handle BETWEEN 16777216 AND 33554431),
                    nv_name_hex TEXT NOT NULL CHECK(length(nv_name_hex)=68),
                    nv_public_area_sha256 TEXT NOT NULL CHECK(length(nv_public_area_sha256)=64),
                    nv_attributes_sha256 TEXT NOT NULL CHECK(length(nv_attributes_sha256)=64),
                    provisioning_id TEXT NOT NULL UNIQUE CHECK(length(provisioning_id)=32),
                    created_at TEXT NOT NULL)""")
                db.execute("""CREATE TABLE IF NOT EXISTS guardian_owner_instances (
                    owner_instance_id TEXT PRIMARY KEY CHECK(length(owner_instance_id)=32),
                    guardian_epoch INTEGER NOT NULL UNIQUE CHECK(guardian_epoch>0),
                    guardian_instance_id TEXT NOT NULL CHECK(length(guardian_instance_id)=32),
                    created_at TEXT NOT NULL)""")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_owner_instances_no_update BEFORE UPDATE ON guardian_owner_instances BEGIN SELECT RAISE(ABORT,'owner instance history is append-only'); END")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_owner_instances_no_delete BEFORE DELETE ON guardian_owner_instances BEGIN SELECT RAISE(ABORT,'owner instance history is append-only'); END")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_anchor_binding_no_update BEFORE UPDATE ON guardian_anchor_binding BEGIN SELECT RAISE(ABORT,'guardian anchor binding is immutable'); END")
                db.execute("CREATE TRIGGER IF NOT EXISTS guardian_anchor_binding_no_delete BEFORE DELETE ON guardian_anchor_binding BEGIN SELECT RAISE(ABORT,'guardian anchor binding is immutable'); END")
                db.execute("""CREATE TABLE IF NOT EXISTS guardian_owner_state (
                    singleton_id INTEGER PRIMARY KEY CHECK(singleton_id=1),
                    guardian_epoch INTEGER NOT NULL CHECK(guardian_epoch>=0),
                    owner_instance_id TEXT UNIQUE,
                    guardian_instance_id TEXT,
                    pid INTEGER CHECK(pid IS NULL OR pid>0),
                    process_creation_filetime INTEGER CHECK(process_creation_filetime IS NULL OR process_creation_filetime>=0),
                    state TEXT NOT NULL CHECK(state IN ('UNOWNED','ACTIVE','RELEASE_INTENT','QUARANTINED')),
                    updated_at TEXT NOT NULL,
                    CHECK((state='UNOWNED' AND owner_instance_id IS NULL AND guardian_instance_id IS NULL AND pid IS NULL AND process_creation_filetime IS NULL)
                       OR (state!='UNOWNED' AND owner_instance_id IS NOT NULL AND guardian_instance_id IS NOT NULL AND pid IS NOT NULL AND process_creation_filetime IS NOT NULL)))""")
                rows = db.execute("SELECT version,checksum FROM xg_schema_migrations WHERE component='guardian_owner_store' ORDER BY version").fetchall()
                if any(version > _MIGRATION_VERSION for version, _ in rows):
                    raise GuardianOwnerStoreError("guardian owner schema is newer than this runtime")
                existing = {version: checksum for version, checksum in rows}
                for version, checksum in existing.items():
                    expected = _MIGRATION_CHECKSUMS.get(version)
                    if expected is None or checksum != expected:
                        raise GuardianOwnerStoreError("guardian owner migration checksum mismatch")
                if 3 in existing and 2 not in existing:
                    raise GuardianOwnerStoreError("guardian owner migration history is incomplete")
                if 2 not in existing:
                    db.execute("INSERT INTO xg_schema_migrations(component,version,checksum,applied_at) VALUES('guardian_owner_store',?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                               (2, _MIGRATION_CHECKSUMS[2]))
                self._migrate_owner_generation_columns(db, migration_recorded=(3 in existing))
                if 3 not in existing:
                    db.execute("INSERT INTO xg_schema_migrations(component,version,checksum,applied_at) VALUES('guardian_owner_store',?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                               (3, _MIGRATION_CHECKSUMS[3]))
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    @staticmethod
    def _migrate_owner_generation_columns(db: sqlite3.Connection, *, migration_recorded: bool) -> None:
        state_columns = {row[1] for row in db.execute("PRAGMA table_info(guardian_owner_state)")}
        history_columns = {row[1] for row in db.execute("PRAGMA table_info(guardian_owner_instances)")}
        old_layout = ("owner_generation" not in state_columns and "owner_generation" not in history_columns
                      and "guardian_epoch" in state_columns and "guardian_epoch" in history_columns)
        new_layout = ("guardian_epoch" not in state_columns and "guardian_epoch" not in history_columns
                      and "owner_generation" in state_columns and "owner_generation" in history_columns)
        if old_layout and not migration_recorded:
            db.execute("ALTER TABLE guardian_owner_instances RENAME COLUMN guardian_epoch TO owner_generation")
            db.execute("ALTER TABLE guardian_owner_state RENAME COLUMN guardian_epoch TO owner_generation")
            return
        if new_layout and migration_recorded:
            return
        raise GuardianOwnerStoreError("owner generation migration schema is partial or inconsistent")

    @staticmethod
    def _binding_from_row(row) -> AnchorBinding | None:
        return None if row is None else AnchorBinding(*row)

    def get_binding(self) -> AnchorBinding | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT tpm_identity_sha256,nv_index_handle,nv_name_hex,nv_public_area_sha256,nv_attributes_sha256,provisioning_id FROM guardian_anchor_binding WHERE singleton_id=1").fetchone()
            return self._binding_from_row(row)

    def get_owner_record(self) -> OwnerRecord | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT owner_generation,owner_instance_id,guardian_instance_id,pid,process_creation_filetime,state FROM guardian_owner_state WHERE singleton_id=1").fetchone()
            return None if row is None else OwnerRecord(*row)

    def record_provisioned_binding(self, binding: AnchorBinding, *, initial_counter: int = 0) -> bool:
        """Persist an already-provisioned anchor; NEVER creates or accesses a TPM index."""
        binding.validate()
        if type(initial_counter) is not int or initial_counter != 0:
            raise GuardianOwnerStoreError("first provisioning requires a separately verified zero-valued NV counter")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT tpm_identity_sha256,nv_index_handle,nv_name_hex,nv_public_area_sha256,nv_attributes_sha256,provisioning_id FROM guardian_anchor_binding WHERE singleton_id=1").fetchone()
                if row is not None:
                    if AnchorBinding(*row) != binding:
                        raise GuardianOwnerStoreError("anchor binding is immutable; reprovisioning requires a separate recovery ceremony")
                    db.execute("COMMIT")
                    return False
                db.execute("INSERT INTO guardian_anchor_binding(singleton_id,tpm_identity_sha256,nv_index_handle,nv_name_hex,nv_public_area_sha256,nv_attributes_sha256,provisioning_id,created_at) VALUES(1,?,?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                           (binding.tpm_identity_sha256,binding.nv_index_handle,binding.nv_name_hex,binding.nv_public_area_sha256,binding.nv_attributes_sha256,binding.provisioning_id))
                db.execute("INSERT INTO guardian_owner_state(singleton_id,owner_generation,state,updated_at) VALUES(1,0,'UNOWNED',strftime('%Y-%m-%dT%H:%M:%fZ','now'))")
                db.execute("COMMIT")
                return True
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def commit_new_owner(self, *, binding: AnchorBinding, expected_db_generation: int,
                         prior_anchor_counter: int, new_anchor_counter: int,
                         expected_prior_owner_instance_id: str | None,
                         owner_instance_id: str, guardian_instance_id: str,
                         pid: int, process_creation_filetime: int,
                         before_commit: Callable[[], None]) -> OwnerRecord:
        """Atomically bind a TPM-observed increment to SQLite; returns no lease.

        Caller must already hold the real cross-process mutex and have completed
        prior-process identity reconciliation. The required same-thread callback
        is executed inside this transaction immediately before SQLite COMMIT.
        """
        binding.validate()
        if any(type(x) is not int or x < 0 for x in (expected_db_generation, prior_anchor_counter, new_anchor_counter)):
            raise ValueError("epoch and counter values must be non-negative integers")
        if new_anchor_counter != prior_anchor_counter + 1:
            raise GuardianOwnerStoreError("TPM counter did not advance by exactly one")
        if expected_db_generation > prior_anchor_counter or new_anchor_counter <= expected_db_generation:
            raise GuardianOwnerStoreError("SQLite/TPM epoch relationship is inconsistent")
        if not re.fullmatch(r"[0-9a-f]{32}", owner_instance_id) or not re.fullmatch(r"[0-9a-f]{32}", guardian_instance_id):
            raise ValueError("instance IDs must be 32 lowercase hex characters")
        if (type(pid) is not int or pid <= 0 or type(process_creation_filetime) is not int
                or not 0 <= process_creation_filetime <= 0x7FFFFFFFFFFFFFFF):
            raise ValueError("process identity is invalid or outside SQLite INTEGER range")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT tpm_identity_sha256,nv_index_handle,nv_name_hex,nv_public_area_sha256,nv_attributes_sha256,provisioning_id FROM guardian_anchor_binding WHERE singleton_id=1").fetchone()
                if row is None or AnchorBinding(*row) != binding:
                    raise GuardianOwnerStoreError("TPM anchor binding missing or changed")
                prior = db.execute("SELECT owner_generation,owner_instance_id,state FROM guardian_owner_state WHERE singleton_id=1").fetchone()
                if prior is None:
                    raise GuardianOwnerStoreError("durable owner state missing; automatic reconstruction is forbidden")
                db_epoch, prior_owner_id, prior_state = prior
                if db_epoch != expected_db_generation or prior_owner_id != expected_prior_owner_instance_id:
                    raise GuardianOwnerStoreError("owner state changed during TPM operation; CAS rejected")
                if prior_state not in {"UNOWNED", "ACTIVE", "RELEASE_INTENT"}:
                    raise GuardianOwnerStoreError("owner state is quarantined or invalid")
                db.execute("INSERT INTO guardian_owner_instances(owner_instance_id,owner_generation,guardian_instance_id,created_at) VALUES(?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                           (owner_instance_id,new_anchor_counter,guardian_instance_id))
                cur = db.execute("UPDATE guardian_owner_state SET owner_generation=?,owner_instance_id=?,guardian_instance_id=?,pid=?,process_creation_filetime=?,state='ACTIVE',updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE singleton_id=1 AND owner_generation=? AND owner_instance_id IS ? AND state=?",
                                  (new_anchor_counter,owner_instance_id,guardian_instance_id,pid,process_creation_filetime,expected_db_generation,expected_prior_owner_instance_id,prior_state))
                if cur.rowcount != 1:
                    raise GuardianOwnerStoreError("owner state CAS update failed")
                before_commit()
                db.execute("COMMIT")
                return OwnerRecord(new_anchor_counter,owner_instance_id,guardian_instance_id,pid,process_creation_filetime,"ACTIVE")
            except Exception as exc:
                if db.in_transaction:
                    try:
                        db.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if isinstance(exc, sqlite3.Error):
                    raise GuardianOwnerCommitUncertain("SQLite owner commit failed or is uncertain; caller MUST NOT issue a lease") from exc
                raise

    def mark_release_intent(self, *, owner_generation: int, owner_instance_id: str) -> None:
        if type(owner_generation) is not int or owner_generation < 1 or not re.fullmatch(r"[0-9a-f]{32}", owner_instance_id):
            raise ValueError("release identity is invalid")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute("UPDATE guardian_owner_state SET state='RELEASE_INTENT',updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE singleton_id=1 AND owner_generation=? AND owner_instance_id=? AND state='ACTIVE'",
                                 (owner_generation, owner_instance_id))
                if cur.rowcount != 1:
                    raise GuardianOwnerStoreError("RELEASE_INTENT CAS rejected")
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def mark_quarantined(self, *, owner_generation: int, owner_instance_id: str,
                         before_commit: Callable[[], None]) -> None:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute("UPDATE guardian_owner_state SET state='QUARANTINED',updated_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE singleton_id=1 AND owner_generation=? AND owner_instance_id=? AND state IN ('ACTIVE','RELEASE_INTENT')",
                                 (owner_generation, owner_instance_id))
                if cur.rowcount != 1:
                    raise GuardianOwnerStoreError("quarantine CAS rejected")
                # Same-thread ownership proof inside this exact transaction,
                # after CAS and immediately before the actual SQLite COMMIT.
                before_commit()
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
