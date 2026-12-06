"""Durable persistence layer for call sessions, idempotency, webhook deduplication, and recipient locks.

Provides:
1. Production PostgreSQL DDL schema with atomic unique constraints and row locks.
2. SqliteTelephonyRepository: local ACID-compliant SQL engine with immediate locking.
3. InMemoryTelephonyRepository: lightweight test fixture.
4. Crash recovery: automatic stale lock recovery after worker restarts.
5. Multi-tenant isolation: every query is scoped strictly by tenant_id.
"""

from __future__ import annotations

import abc
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:
    psycopg = None
    dict_row = None

try:
    from psycopg_pool import ConnectionPool
except ImportError:
    ConnectionPool = None

from src.telephony.base import (
    CallDirection,
    CallSessionInfo,
    CallStatus,
    ExotelCredentials,
    TwilioCredentials,
)
from src.telephony.circuit_breaker import DispatchStatus
from src.core.db_config import (
    get_runtime_db_url,
    get_maintenance_db_url,
    get_migration_db_url,
    verify_runtime_identity,
    verify_maintenance_identity,
    redact_db_url,
    redact_exception_message,
    DatabaseIdentityError,
    DatabaseMigrationError,
    RuntimeDatabaseIdentityError,
    MaintenanceAuthorizationError,
)

from src.core.schema_migrations import MIGRATION_DDL_SQL
from src.core.model_persistence import (
    CredentialContext,
    EnvelopeEncryptionEngine,
    InvalidKeyError,
    KMSProvider,
)
from src.telephony.sfu_fencing import (
    TakeoverState,
    build_generation_isolated_room_name,
    build_livekit_participant_identity,
    build_livekit_room_name,
    parse_pending_eviction_identities,
)

logger = logging.getLogger(__name__)

# Consolidated single authoritative DDL alias (resolves AUD-D-002 duplication)
POSTGRES_SCHEMA_SQL = MIGRATION_DDL_SQL


@dataclass
class StreamReservation:
    reservation_id: str
    owner_id: str
    tenant_id: str
    carrier: str
    call_sid: str
    state: str
    created_at: float
    lease_expires_at: float
    last_heartbeat_at: float
    released_at: Optional[float] = None
    fencing_generation: int = 1
    livekit_room: Optional[str] = None
    participant_identity: Optional[str] = None
    takeover_state: str = TakeoverState.ACTIVE_NEW.value
    prev_owner_id: Optional[str] = None
    prev_fencing_generation: Optional[int] = None
    prev_participant_identity: Optional[str] = None
    prev_livekit_room: Optional[str] = None
    pending_eviction_identities: str = "[]"
    eviction_requested_at: Optional[float] = None
    eviction_confirmed_at: Optional[float] = None
    eviction_attempts: int = 0
    eviction_last_error: Optional[str] = None


@dataclass
class EdgeSessionRecord:
    tenant_id: str
    carrier: str
    call_sid: str
    edge_session_id: str
    edge_node_id: str
    owner_worker_id: str
    fencing_generation: int
    state: str
    takeover_state: str
    socket_open: bool
    socket_closed_at: Optional[float]
    created_at: float
    lease_expires_at: float
    updated_at: float
    revoked_at: Optional[float] = None
    revoked_reason: Optional[str] = None
    prev_edge_session_id: Optional[str] = None
    prev_edge_node_id: Optional[str] = None
    prev_fencing_generation: Optional[int] = None
    pending_revocations: str = "[]"


def _row_to_stream_reservation(row: Any, *, tenant_id: Optional[str] = None, clean_carrier: Optional[str] = None) -> StreamReservation:
    keys = row.keys() if hasattr(row, "keys") else row
    def _get(col: str, default: Any = None) -> Any:
        try:
            return row[col] if col in keys else default
        except Exception:
            return default

    return StreamReservation(
        reservation_id=row["reservation_id"],
        owner_id=row["owner_id"],
        tenant_id=tenant_id if tenant_id is not None else row["tenant_id"],
        carrier=clean_carrier if clean_carrier is not None else row["carrier"],
        call_sid=_get("call_sid", ""),
        state=row["state"],
        created_at=float(row["created_at"]),
        lease_expires_at=float(row["lease_expires_at"]),
        last_heartbeat_at=float(row["last_heartbeat_at"]),
        released_at=row["released_at"],
        fencing_generation=int(_get("fencing_generation", 1) or 1),
        livekit_room=_get("livekit_room"),
        participant_identity=_get("participant_identity"),
        takeover_state=str(_get("takeover_state") or TakeoverState.ACTIVE_NEW.value),
        prev_owner_id=_get("prev_owner_id"),
        prev_fencing_generation=int(row["prev_fencing_generation"]) if _get("prev_fencing_generation") is not None else None,
        prev_participant_identity=_get("prev_participant_identity"),
        prev_livekit_room=_get("prev_livekit_room"),
        pending_eviction_identities=str(_get("pending_eviction_identities") or "[]"),
        eviction_requested_at=float(row["eviction_requested_at"]) if _get("eviction_requested_at") is not None else None,
        eviction_confirmed_at=float(row["eviction_confirmed_at"]) if _get("eviction_confirmed_at") is not None else None,
        eviction_attempts=int(_get("eviction_attempts", 0) or 0),
        eviction_last_error=_get("eviction_last_error"),
    )


def _row_to_edge_session(row: Any, *, tenant_id: Optional[str] = None, clean_carrier: Optional[str] = None) -> EdgeSessionRecord:
    return EdgeSessionRecord(
        tenant_id=tenant_id if tenant_id is not None else row["tenant_id"],
        carrier=clean_carrier if clean_carrier is not None else row["carrier"],
        call_sid=row["call_sid"],
        edge_session_id=row["edge_session_id"],
        edge_node_id=row["edge_node_id"],
        owner_worker_id=row["owner_worker_id"],
        fencing_generation=int(row["fencing_generation"]),
        state=row["state"],
        takeover_state=row["takeover_state"],
        socket_open=bool(row["socket_open"]),
        socket_closed_at=float(row["socket_closed_at"]) if row["socket_closed_at"] is not None else None,
        created_at=float(row["created_at"]),
        lease_expires_at=float(row["lease_expires_at"]),
        updated_at=float(row["updated_at"]),
        revoked_at=float(row["revoked_at"]) if row["revoked_at"] is not None else None,
        revoked_reason=row["revoked_reason"],
        prev_edge_session_id=row["prev_edge_session_id"],
        prev_edge_node_id=row["prev_edge_node_id"],
        prev_fencing_generation=int(row["prev_fencing_generation"]) if row["prev_fencing_generation"] is not None else None,
        pending_revocations=str(row["pending_revocations"] or "[]"),
    )


def _merge_pending_entries(
    old_pending_raw: Any,
    prev_owner: Optional[str],
    prev_gen: Optional[int],
    prev_identity: Optional[str],
    prev_room: Optional[str] = None,
) -> List[Dict[str, Any]]:
    entries = parse_pending_eviction_identities(old_pending_raw)
    existing = {e["identity"] for e in entries}
    if prev_identity and prev_identity not in existing and prev_gen is not None:
        entries.append(
            {
                "owner_id": str(prev_owner or ""),
                "generation": int(prev_gen),
                "identity": str(prev_identity),
                "room": str(prev_room or ""),
            }
        )
    return entries


class BaseTelephonyRepository(abc.ABC):
    """Abstract contract for durable telephony persistence and transaction controls."""

    @abc.abstractmethod
    def acquire_recipient_lock(
        self, tenant_id: str, recipient_number: str, idempotency_key: str, ttl_seconds: float = 300.0
    ) -> Tuple[bool, Optional[str]]:
        """Atomically acquires an exclusive in-flight dial lock on a recipient number."""
        pass

    @abc.abstractmethod
    def release_recipient_lock(self, tenant_id: str, recipient_number: str, idempotency_key: str) -> bool:
        """Atomically releases recipient dial lock upon call completion or definitive failure."""
        pass

    @abc.abstractmethod
    def register_idempotency_dispatch(
        self, tenant_id: str, idempotency_key: str, carrier: str, to_number: str
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        """Atomically registers an outbound dispatch attempt; rejects duplicates."""
        pass

    @abc.abstractmethod
    def record_dispatch_result(
        self,
        tenant_id: str,
        idempotency_key: str,
        status: DispatchStatus,
        carrier_call_sid: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> None:
        """Records definitive success, definitive failure, or ambiguous timeout."""
        pass

    @abc.abstractmethod
    def record_webhook_event(
        self, tenant_id: str, event_id: str, carrier: str, payload_hash: str
    ) -> Tuple[bool, Optional[str]]:
        """Atomically deduplicates incoming webhook events. Rejects replayed events."""
        pass

    def consume_stream_token(
        self, tenant_id: str, token_nonce: str, carrier: str, call_sid: str, expires_at: float
    ) -> Tuple[bool, Optional[str]]:
        """Atomically consumes a one-time WebSocket stream token so replays are rejected."""
        import hashlib

        event_id = f"ws_stream_token:{carrier}:{call_sid}:{token_nonce}"
        payload_hash = hashlib.sha256(f"{tenant_id}|{event_id}|{int(expires_at)}".encode("utf-8")).hexdigest()
        ok, err = self.record_webhook_event(tenant_id, event_id, carrier, payload_hash)
        if not ok:
            if err and "DUPLICATE_WEBHOOK_EVENT" in err:
                return False, "STREAM_TOKEN_REPLAYED: WebSocket stream token has already been consumed."
            return False, err or "STREAM_TOKEN_CONSUME_FAILED"
        return True, None

    @abc.abstractmethod
    def acquire_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        owner_id: Optional[str] = None,
        ttl_sec: float = 60.0,
        livekit_room: Optional[str] = None,
        require_takeover_eviction: Optional[bool] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        """Atomically acquires exclusive ownership of `(tenant_id, carrier, call_sid)`."""
        pass

    @abc.abstractmethod
    def renew_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        ttl_sec: float = 60.0,
        expected_generation: Optional[int] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        """Atomically extends active lease only if caller matches current owner and generation and lease has not expired."""
        pass

    @abc.abstractmethod
    def release_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: Optional[int] = None,
    ) -> bool:
        """Releases active reservation ONLY when `owner_id` (and optional `expected_generation`) matches current holder."""
        pass

    def validate_stream_ownership(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        expected_generation: Optional[int] = None,
        *,
        require_eviction_confirmed: bool = True,
    ) -> Tuple[bool, Optional[int], Optional[str]]:
        """Validates durable active lease ownership and monotonic fencing generation."""
        return False, None, "NOT_IMPLEMENTED"

    def update_stream_participant_identity(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        participant_identity: str,
        *,
        expected_generation: int,
        livekit_room: Optional[str] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        """Owner- and generation-checked participant identity persistence update."""
        return False, None, "NOT_IMPLEMENTED"

    def mark_stream_eviction_requested(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: int,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        return False, None, "NOT_IMPLEMENTED"

    def record_stream_eviction_failure(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        expected_generation: int,
        error_detail: str,
    ) -> Tuple[bool, Optional[str]]:
        return False, "NOT_IMPLEMENTED"

    def confirm_stream_eviction(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: int,
        activate: bool = True,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        return False, None, "NOT_IMPLEMENTED"

    def get_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
    ) -> Optional[StreamReservation]:
        return None

    @abc.abstractmethod
    def reconcile_ambiguous_call(
        self, tenant_id: str, idempotency_key: str, confirmed_carrier_status: str, carrier_call_sid: Optional[str] = None
    ) -> Tuple[bool, str]:
        """Reconciles ambiguous timeout state with carrier status before freeing locks."""
        pass

    @abc.abstractmethod
    def recover_stale_locks(self, current_time: Optional[float] = None) -> int:
        """Recovers expired locks left stranded by worker crashes."""
        pass

    @abc.abstractmethod
    def save_call_session(self, session: CallSessionInfo) -> None:
        pass

    @abc.abstractmethod
    def get_call_session(self, tenant_id: str, call_sid: str) -> Optional[CallSessionInfo]:
        pass

    def health_check(self) -> bool:
        """Override in persistent backends to verify connectivity."""
        return True

    def close(self) -> None:
        """Closes any underlying connection pools or database handles."""
        pass


class SqliteTelephonyRepository(BaseTelephonyRepository):
    """Local ACID-compliant SQLite implementation enforcing transactional locks and constraints."""

    def __init__(self, db_path: str = ":memory:"):
        self.db_path = db_path
        self._lock = threading.Lock()
        if self.db_path == ":memory:":
            self._shared_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._shared_conn.row_factory = sqlite3.Row
            self._shared_conn.execute("PRAGMA foreign_keys = ON")
        else:
            self._shared_conn = None
        self._init_db()

    def _get_connection(self) -> sqlite3.Connection:
        if self._shared_conn is not None:
            return self._shared_conn
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._get_connection() as conn:
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS telephony_call_sessions (
                tenant_id TEXT NOT NULL,
                call_sid TEXT NOT NULL,
                carrier TEXT NOT NULL,
                direction TEXT NOT NULL,
                from_number TEXT NOT NULL,
                to_number TEXT NOT NULL,
                status TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                started_at REAL NOT NULL,
                ended_at REAL,
                recording_url TEXT,
                media_stream_id TEXT,
                sip_target_uri TEXT,
                custom_metadata TEXT,
                PRIMARY KEY (tenant_id, call_sid)
            );

            CREATE TABLE IF NOT EXISTS telephony_idempotency_records (
                tenant_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                carrier TEXT NOT NULL,
                to_number TEXT NOT NULL,
                status TEXT NOT NULL,
                carrier_call_sid TEXT,
                created_at REAL NOT NULL,
                reconciled INTEGER NOT NULL DEFAULT 0,
                reconciliation_notes TEXT,
                PRIMARY KEY (tenant_id, idempotency_key)
            );

            CREATE TABLE IF NOT EXISTS telephony_recipient_locks (
                tenant_id TEXT NOT NULL,
                recipient_number TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                acquired_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, recipient_number)
            );

            CREATE TABLE IF NOT EXISTS telephony_webhook_events (
                tenant_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                carrier TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                received_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, event_id)
            );

            CREATE TABLE IF NOT EXISTS telephony_tenant_credentials (
                tenant_id TEXT NOT NULL,
                carrier TEXT NOT NULL,
                account_sid TEXT NOT NULL,
                auth_token_encrypted TEXT NOT NULL,
                api_key TEXT,
                caller_id TEXT NOT NULL,
                config_json TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, carrier)
            );

            CREATE TABLE IF NOT EXISTS telephony_stream_reservations (
                tenant_id TEXT NOT NULL,
                carrier TEXT NOT NULL,
                call_sid TEXT NOT NULL,
                reservation_id TEXT NOT NULL,
                owner_id TEXT NOT NULL,
                fencing_generation INTEGER NOT NULL DEFAULT 1,
                livekit_room TEXT,
                participant_identity TEXT,
                takeover_state TEXT NOT NULL DEFAULT 'ACTIVE_NEW',
                prev_owner_id TEXT,
                prev_fencing_generation INTEGER,
                prev_participant_identity TEXT,
                prev_livekit_room TEXT,
                pending_eviction_identities TEXT NOT NULL DEFAULT '[]',
                eviction_requested_at REAL,
                eviction_confirmed_at REAL,
                eviction_attempts INTEGER NOT NULL DEFAULT 0,
                eviction_last_error TEXT,
                state TEXT NOT NULL DEFAULT 'ACTIVE',
                created_at REAL NOT NULL,
                lease_expires_at REAL NOT NULL,
                last_heartbeat_at REAL NOT NULL,
                released_at REAL,
                PRIMARY KEY (tenant_id, carrier, call_sid)
            );

            CREATE TABLE IF NOT EXISTS carrier_edge_sessions (
                tenant_id TEXT NOT NULL,
                carrier TEXT NOT NULL,
                call_sid TEXT NOT NULL,
                edge_session_id TEXT NOT NULL,
                edge_node_id TEXT NOT NULL,
                owner_worker_id TEXT NOT NULL,
                fencing_generation INTEGER NOT NULL DEFAULT 1,
                state TEXT NOT NULL DEFAULT 'ACTIVE',
                takeover_state TEXT NOT NULL DEFAULT 'EDGE_NEW_SESSION_RESERVED',
                socket_open INTEGER NOT NULL DEFAULT 1,
                socket_closed_at REAL,
                created_at REAL NOT NULL,
                lease_expires_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                revoked_at REAL,
                revoked_reason TEXT,
                prev_edge_session_id TEXT,
                prev_edge_node_id TEXT,
                prev_fencing_generation INTEGER,
                pending_revocations TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY (tenant_id, carrier, call_sid)
            );

            CREATE TABLE IF NOT EXISTS carrier_edge_authorizations (
                tenant_id TEXT NOT NULL,
                nonce TEXT NOT NULL,
                edge_session_id TEXT NOT NULL,
                carrier TEXT NOT NULL,
                call_sid TEXT NOT NULL,
                fencing_generation INTEGER NOT NULL,
                worker_id TEXT NOT NULL,
                issued_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                consumed_at REAL,
                revoked_at REAL,
                PRIMARY KEY (tenant_id, nonce)
            );

            CREATE TABLE IF NOT EXISTS carrier_edge_audit_events (
                audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                tenant_id TEXT NOT NULL,
                carrier TEXT NOT NULL,
                call_sid TEXT NOT NULL,
                edge_session_id TEXT,
                fencing_generation INTEGER,
                event_type TEXT NOT NULL,
                detail TEXT,
                created_at REAL NOT NULL
            );
            """)
            # Additive schema safety for existing local SQLite test files
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(telephony_stream_reservations)").fetchall()
            }
            add_cols = {
                "fencing_generation": "INTEGER NOT NULL DEFAULT 1",
                "livekit_room": "TEXT",
                "participant_identity": "TEXT",
                "takeover_state": "TEXT NOT NULL DEFAULT 'ACTIVE_NEW'",
                "prev_owner_id": "TEXT",
                "prev_fencing_generation": "INTEGER",
                "prev_participant_identity": "TEXT",
                "prev_livekit_room": "TEXT",
                "pending_eviction_identities": "TEXT NOT NULL DEFAULT '[]'",
                "eviction_requested_at": "REAL",
                "eviction_confirmed_at": "REAL",
                "eviction_attempts": "INTEGER NOT NULL DEFAULT 0",
                "eviction_last_error": "TEXT",
            }
            for col_name, col_ddl in add_cols.items():
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE telephony_stream_reservations ADD COLUMN {col_name} {col_ddl}")

    def acquire_recipient_lock(
        self, tenant_id: str, recipient_number: str, idempotency_key: str, ttl_seconds: float = 300.0
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        clean_num = recipient_number.strip().replace(" ", "").replace("-", "")
        expires = now + ttl_seconds

        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # 1. Check existing lock
            cursor = conn.execute(
                "SELECT idempotency_key, expires_at FROM telephony_recipient_locks WHERE tenant_id = ? AND recipient_number = ?",
                (tenant_id, clean_num),
            )
            row = cursor.fetchone()
            if row:
                existing_key = row["idempotency_key"]
                existing_expiry = row["expires_at"]
                if existing_expiry > now:
                    if existing_key == idempotency_key:
                        # Re-entrant lock for same idempotency key
                        return True, None
                    return (
                        False,
                        f"ACTIVE_CALL_IN_FLIGHT: A call to recipient '{recipient_number}' is already in flight "
                        f"(lock expires in {existing_expiry - now:.1f}s). Simultaneous dialing blocked.",
                    )
                else:
                    # Expired lock: crash recovery
                    conn.execute(
                        "UPDATE telephony_recipient_locks SET idempotency_key = ?, acquired_at = ?, expires_at = ? "
                        "WHERE tenant_id = ? AND recipient_number = ?",
                        (idempotency_key, now, expires, tenant_id, clean_num),
                    )
                    return True, None

            # 2. Insert new lock
            conn.execute(
                "INSERT INTO telephony_recipient_locks (tenant_id, recipient_number, idempotency_key, acquired_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (tenant_id, clean_num, idempotency_key, now, expires),
            )
            return True, None

    def release_recipient_lock(self, tenant_id: str, recipient_number: str, idempotency_key: str) -> bool:
        clean_num = recipient_number.strip().replace(" ", "").replace("-", "")
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "DELETE FROM telephony_recipient_locks WHERE tenant_id = ? AND recipient_number = ? AND idempotency_key = ?",
                (tenant_id, clean_num, idempotency_key),
            )
            return cursor.rowcount > 0

    def register_idempotency_dispatch(
        self, tenant_id: str, idempotency_key: str, carrier: str, to_number: str
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        now = time.time()
        clean_num = to_number.strip().replace(" ", "").replace("-", "")

        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "SELECT status, reconciled, carrier_call_sid FROM telephony_idempotency_records "
                "WHERE tenant_id = ? AND idempotency_key = ?",
                (tenant_id, idempotency_key),
            )
            existing = cursor.fetchone()
            if existing:
                status = existing["status"]
                reconciled = bool(existing["reconciled"])
                if status in (DispatchStatus.PENDING, DispatchStatus.DISPATCHED):
                    return False, f"DUPLICATE_IDEMPOTENCY_KEY: Dispatch '{idempotency_key}' is already active.", dict(existing)
                if status == DispatchStatus.AMBIGUOUS_TIMEOUT and not reconciled:
                    return (
                        False,
                        f"RECONCILIATION_REQUIRED: Previous dispatch for key '{idempotency_key}' timed out "
                        "with ambiguous outcome. Must reconcile carrier state before re-dispatching.",
                        dict(existing),
                    )

            conn.execute(
                "INSERT OR REPLACE INTO telephony_idempotency_records "
                "(tenant_id, idempotency_key, carrier, to_number, status, created_at, reconciled) "
                "VALUES (?, ?, ?, ?, ?, ?, 0)",
                (tenant_id, idempotency_key, carrier, clean_num, DispatchStatus.PENDING.value, now),
            )
            return True, None, None

    def record_dispatch_result(
        self,
        tenant_id: str,
        idempotency_key: str,
        status: DispatchStatus,
        carrier_call_sid: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> None:
        reconciled = 1 if status in (DispatchStatus.DISPATCHED, DispatchStatus.COMPLETED, DispatchStatus.FAILED) else 0
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE telephony_idempotency_records SET status = ?, carrier_call_sid = ?, reconciled = ?, reconciliation_notes = ? "
                "WHERE tenant_id = ? AND idempotency_key = ?",
                (status.value, carrier_call_sid, reconciled, notes, tenant_id, idempotency_key),
            )

    def record_webhook_event(
        self, tenant_id: str, event_id: str, carrier: str, payload_hash: str
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "SELECT event_id FROM telephony_webhook_events WHERE tenant_id = ? AND event_id = ?",
                (tenant_id, event_id),
            )
            if cursor.fetchone():
                return False, f"DUPLICATE_WEBHOOK_EVENT: Webhook identifier '{event_id}' has already been processed."

            conn.execute(
                "INSERT INTO telephony_webhook_events (tenant_id, event_id, carrier, payload_hash, received_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (tenant_id, event_id, carrier, payload_hash, now),
            )
            return True, None

    def reconcile_ambiguous_call(
        self, tenant_id: str, idempotency_key: str, confirmed_carrier_status: str, carrier_call_sid: Optional[str] = None
    ) -> Tuple[bool, str]:
        status_lower = confirmed_carrier_status.lower()
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "SELECT to_number FROM telephony_idempotency_records WHERE tenant_id = ? AND idempotency_key = ?",
                (tenant_id, idempotency_key),
            )
            record = cursor.fetchone()
            if not record:
                return False, f"Unknown idempotency key '{idempotency_key}' for tenant '{tenant_id}'."

            to_number = record["to_number"]
            if status_lower in ("initiated", "ringing", "in-progress", "completed", "answered"):
                new_status = DispatchStatus.DISPATCHED.value
                notes = f"Reconciled: Carrier verified call dialed ({status_lower})."
                conn.execute(
                    "UPDATE telephony_idempotency_records SET status = ?, carrier_call_sid = ?, reconciled = 1, reconciliation_notes = ? "
                    "WHERE tenant_id = ? AND idempotency_key = ?",
                    (new_status, carrier_call_sid, notes, tenant_id, idempotency_key),
                )
                return True, f"Reconciled: Carrier established call with SID {carrier_call_sid}."
            else:
                # Carrier verified call was never placed or immediately aborted
                new_status = DispatchStatus.FAILED.value
                notes = f"Reconciled: Carrier verified call never established ({status_lower})."
                conn.execute(
                    "UPDATE telephony_idempotency_records SET status = ?, reconciled = 1, reconciliation_notes = ? "
                    "WHERE tenant_id = ? AND idempotency_key = ?",
                    (new_status, notes, tenant_id, idempotency_key),
                )
                # Safely release recipient lock
                conn.execute(
                    "DELETE FROM telephony_recipient_locks WHERE tenant_id = ? AND recipient_number = ?",
                    (tenant_id, to_number),
                )
                return True, "Reconciled: Verified call never placed. Recipient lock released safely."

    def recover_stale_locks(self, current_time: Optional[float] = None) -> int:
        now = current_time or time.time()
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "DELETE FROM telephony_recipient_locks WHERE expires_at < ?", (now,)
            )
            recovered = cursor.rowcount
            if recovered > 0:
                logger.warning("Recovered %d expired/stale recipient locks after worker crash.", recovered)
            return recovered

    def save_call_session(self, session: CallSessionInfo) -> None:
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR REPLACE INTO telephony_call_sessions "
                "(tenant_id, call_sid, carrier, direction, from_number, to_number, status, agent_id, started_at, ended_at, recording_url, media_stream_id, sip_target_uri, custom_metadata) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    session.tenant_id,
                    session.call_sid,
                    session.carrier,
                    session.direction.value,
                    session.from_number,
                    session.to_number,
                    session.status.value,
                    session.agent_id,
                    session.started_at,
                    session.ended_at,
                    session.recording_url,
                    session.media_stream_id,
                    session.sip_target_uri,
                    json.dumps(session.custom_metadata),
                ),
            )

    def get_call_session(self, tenant_id: str, call_sid: str) -> Optional[CallSessionInfo]:
        with self._lock, self._get_connection() as conn:
            cursor = conn.execute(
                "SELECT * FROM telephony_call_sessions WHERE tenant_id = ? AND call_sid = ?",
                (tenant_id, call_sid),
            )
            row = cursor.fetchone()
            if not row:
                return None
            return CallSessionInfo(
                call_sid=row["call_sid"],
                carrier=row["carrier"],
                from_number=row["from_number"],
                to_number=row["to_number"],
                direction=CallDirection(row["direction"]),
                status=CallStatus(row["status"]),
                tenant_id=row["tenant_id"],
                agent_id=row["agent_id"],
                started_at=row["started_at"],
                ended_at=row["ended_at"],
                recording_url=row["recording_url"],
                media_stream_id=row["media_stream_id"],
                sip_target_uri=row["sip_target_uri"],
                custom_metadata=json.loads(row["custom_metadata"] or "{}"),
            )

    def acquire_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        owner_id: Optional[str] = None,
        ttl_sec: float = 60.0,
        livekit_room: Optional[str] = None,
        require_takeover_eviction: Optional[bool] = None,
        isolate_rooms: bool = False,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive.")
        now = time.time()
        lease_exp = now + ttl_sec
        res_id = f"res-{uuid.uuid4().hex}"
        own_id = owner_id or f"owner-{uuid.uuid4().hex}"
        clean_carrier = carrier.strip().lower()
        target_room = (
            build_generation_isolated_room_name(tenant_id, clean_carrier, call_sid, 1)
            if isolate_rooms and not livekit_room
            else (livekit_room or build_livekit_room_name(tenant_id, call_sid)).strip()
        )

        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM telephony_stream_reservations WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                (tenant_id, clean_carrier, call_sid),
            ).fetchone()
            if row and row["state"] == "ACTIVE" and float(row["lease_expires_at"]) > now:
                return (
                    False,
                    None,
                    f"STREAM_RESERVATION_CONFLICT: Active reservation '{row['reservation_id']}' already held.",
                )

            if row is None:
                new_gen = 1
                new_ident = build_livekit_participant_identity(tenant_id, clean_carrier, call_sid, own_id, new_gen)
                takeover_state = TakeoverState.ACTIVE_NEW.value
                prev_owner = None
                prev_gen = None
                prev_ident = None
                prev_room = None
                pending_json = "[]"
                final_room = target_room
            else:
                old_gen = int(row["fencing_generation"] or 1)
                new_gen = old_gen + 1
                new_ident = build_livekit_participant_identity(tenant_id, clean_carrier, call_sid, own_id, new_gen)
                old_room = str(row["livekit_room"] or "").strip() or None
                if isolate_rooms:
                    final_room = (
                        livekit_room.strip()
                        if livekit_room
                        else build_generation_isolated_room_name(tenant_id, clean_carrier, call_sid, new_gen)
                    )
                else:
                    final_room = old_room or target_room
                old_state = str(row["state"] or "")
                old_ts = str(row["takeover_state"] or TakeoverState.ACTIVE_NEW.value)
                old_pending = parse_pending_eviction_identities(row["pending_eviction_identities"])
                needs_eviction = bool(
                    require_takeover_eviction is True
                    or old_state != "RELEASED"
                    or old_ts != TakeoverState.ACTIVE_NEW.value
                    or old_pending
                )
                if needs_eviction:
                    takeover_state = TakeoverState.TAKEOVER_PENDING.value
                    prev_owner = row["owner_id"]
                    prev_gen = old_gen
                    prev_ident = str(row["participant_identity"] or "").strip() or (
                        build_livekit_participant_identity(tenant_id, clean_carrier, call_sid, str(prev_owner), old_gen)
                        if prev_owner
                        else None
                    )
                    prev_room = old_room
                    merged = _merge_pending_entries(old_pending, prev_owner, prev_gen, prev_ident, prev_room=old_room)
                    pending_json = json.dumps(merged)
                else:
                    takeover_state = TakeoverState.ACTIVE_NEW.value
                    prev_owner = None
                    prev_gen = None
                    prev_ident = None
                    prev_room = None
                    pending_json = "[]"

            conn.execute(
                """
                INSERT INTO telephony_stream_reservations (
                    tenant_id, carrier, call_sid, reservation_id, owner_id, fencing_generation,
                    livekit_room, participant_identity, takeover_state,
                    prev_owner_id, prev_fencing_generation, prev_participant_identity, prev_livekit_room,
                    pending_eviction_identities, eviction_requested_at, eviction_confirmed_at,
                    eviction_attempts, eviction_last_error,
                    state, created_at, lease_expires_at, last_heartbeat_at, released_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, NULL, 'ACTIVE', ?, ?, ?, NULL)
                ON CONFLICT (tenant_id, carrier, call_sid) DO UPDATE SET
                    reservation_id = excluded.reservation_id,
                    owner_id = excluded.owner_id,
                    fencing_generation = excluded.fencing_generation,
                    livekit_room = excluded.livekit_room,
                    participant_identity = excluded.participant_identity,
                    takeover_state = excluded.takeover_state,
                    prev_owner_id = excluded.prev_owner_id,
                    prev_fencing_generation = excluded.prev_fencing_generation,
                    prev_participant_identity = excluded.prev_participant_identity,
                    prev_livekit_room = excluded.prev_livekit_room,
                    pending_eviction_identities = excluded.pending_eviction_identities,
                    eviction_requested_at = NULL,
                    eviction_confirmed_at = NULL,
                    eviction_attempts = 0,
                    eviction_last_error = NULL,
                    state = 'ACTIVE',
                    created_at = excluded.created_at,
                    lease_expires_at = excluded.lease_expires_at,
                    last_heartbeat_at = excluded.last_heartbeat_at,
                    released_at = NULL
                """,
                (
                    tenant_id, clean_carrier, call_sid, res_id, own_id, new_gen,
                    final_room, new_ident, takeover_state,
                    prev_owner, prev_gen, prev_ident, prev_room, pending_json,
                    now, lease_exp, now,
                ),
            )
            saved = conn.execute(
                "SELECT * FROM telephony_stream_reservations WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                (tenant_id, clean_carrier, call_sid),
            ).fetchone()
        return True, _row_to_stream_reservation(saved, tenant_id=tenant_id, clean_carrier=clean_carrier), None

    def renew_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        ttl_sec: float = 60.0,
        expected_generation: Optional[int] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        now = time.time()
        new_exp = now + ttl_sec
        clean_carrier = carrier.strip().lower()
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            sql = (
                "UPDATE telephony_stream_reservations "
                "SET lease_expires_at = ?, last_heartbeat_at = ? "
                "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? "
                "AND owner_id = ? AND state = 'ACTIVE' AND lease_expires_at > ?"
            )
            params: List[Any] = [new_exp, now, tenant_id, clean_carrier, call_sid, owner_id, now]
            if expected_generation is not None:
                sql += " AND fencing_generation = ?"
                params.append(int(expected_generation))
            cur = conn.execute(sql, tuple(params))
            if cur.rowcount == 0:
                return False, None, "RESERVATION_NOT_ACTIVE_OR_SUPERSEDED"
            row = conn.execute(
                "SELECT * FROM telephony_stream_reservations WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                (tenant_id, clean_carrier, call_sid),
            ).fetchone()
        return True, _row_to_stream_reservation(row), None

    def release_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: Optional[int] = None,
    ) -> bool:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        with self._lock, self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            sql = (
                "UPDATE telephony_stream_reservations "
                "SET state = 'RELEASED', released_at = ? "
                "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? "
                "AND owner_id = ? AND state = 'ACTIVE'"
            )
            params: List[Any] = [now, tenant_id, clean_carrier, call_sid, owner_id]
            if expected_generation is not None:
                sql += " AND fencing_generation = ?"
                params.append(int(expected_generation))
            cur = conn.execute(sql, tuple(params))
            return cur.rowcount > 0

    def get_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
    ) -> Optional[StreamReservation]:
        clean_carrier = carrier.strip().lower()
        with self._lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM telephony_stream_reservations WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                (tenant_id, clean_carrier, call_sid),
            ).fetchone()
            if not row:
                return None
            return _row_to_stream_reservation(row)

    def validate_stream_ownership(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        expected_generation: Optional[int] = None,
        *,
        require_eviction_confirmed: bool = True,
    ) -> Tuple[bool, Optional[int], Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self._lock, self._get_connection() as conn:
                row = conn.execute(
                    "SELECT owner_id, fencing_generation, state, lease_expires_at, takeover_state FROM telephony_stream_reservations "
                    "WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                    (tenant_id, clean_carrier, call_sid),
                ).fetchone()
                if not row:
                    return False, None, "RESERVATION_MISSING"
                gen = int(row["fencing_generation"])
                if row["state"] != "ACTIVE" or float(row["lease_expires_at"]) <= now:
                    return False, gen, "RESERVATION_INACTIVE_OR_EXPIRED"
                if row["owner_id"] != owner_id:
                    return False, gen, "OWNER_MISMATCH"
                if expected_generation is not None and gen != int(expected_generation):
                    return False, gen, "STALE_FENCING_GENERATION"
                tstate = str(row["takeover_state"] or TakeoverState.ACTIVE_NEW.value)
                if require_eviction_confirmed and tstate not in (
                    TakeoverState.EVICTION_CONFIRMED.value,
                    TakeoverState.ACTIVE_NEW.value,
                ):
                    return False, gen, f"TAKEOVER_EVICTION_PENDING:{tstate}"
                return True, gen, None
        except Exception as exc:
            logger.error("SQLite stream ownership validation failed closed: %s", redact_exception_message(exc))
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def update_stream_participant_identity(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        participant_identity: str,
        *,
        expected_generation: int,
        livekit_room: Optional[str] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        clean_carrier = carrier.strip().lower()
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if livekit_room:
                    cur = conn.execute(
                        "UPDATE telephony_stream_reservations SET participant_identity = ?, livekit_room = ? "
                        "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? AND owner_id = ? AND fencing_generation = ? AND state = 'ACTIVE'",
                        (participant_identity, livekit_room, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation)),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE telephony_stream_reservations SET participant_identity = ? "
                        "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? AND owner_id = ? AND fencing_generation = ? AND state = 'ACTIVE'",
                        (participant_identity, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation)),
                    )
                if cur.rowcount == 0:
                    return False, None, "OWNERSHIP_OR_GENERATION_MISMATCH"
                row = conn.execute(
                    "SELECT * FROM telephony_stream_reservations WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                    (tenant_id, clean_carrier, call_sid),
                ).fetchone()
                return True, _row_to_stream_reservation(row), None
        except Exception as exc:
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def mark_stream_eviction_requested(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: int,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE telephony_stream_reservations SET "
                    "takeover_state = 'EVICTION_REQUESTED', "
                    "eviction_requested_at = COALESCE(eviction_requested_at, ?), "
                    "eviction_attempts = eviction_attempts + 1 "
                    "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? "
                    "AND owner_id = ? AND fencing_generation = ? AND state = 'ACTIVE' AND lease_expires_at > ? "
                    "AND takeover_state IN ('TAKEOVER_PENDING', 'EVICTION_REQUESTED')",
                    (now, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation), now),
                )
                if cur.rowcount == 0:
                    return False, None, "EVICTION_REQUEST_NOT_ELIGIBLE"
                row = conn.execute(
                    "SELECT * FROM telephony_stream_reservations WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                    (tenant_id, clean_carrier, call_sid),
                ).fetchone()
                return True, _row_to_stream_reservation(row), None
        except Exception as exc:
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def record_stream_eviction_failure(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        expected_generation: int,
        error_detail: str,
    ) -> Tuple[bool, Optional[str]]:
        clean_carrier = carrier.strip().lower()
        safe_err = redact_exception_message(Exception(str(error_detail or "EVICTION_FAILED")))[:180]
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE telephony_stream_reservations SET eviction_last_error = ? "
                    "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? AND owner_id = ? AND fencing_generation = ?",
                    (safe_err, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation)),
                )
                return cur.rowcount > 0, (None if cur.rowcount > 0 else "OWNERSHIP_OR_GENERATION_MISMATCH")
        except Exception as exc:
            return False, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def confirm_stream_eviction(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: int,
        activate: bool = True,
        target_state_override: Optional[str] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        target_state = (
            target_state_override
            if target_state_override
            else (TakeoverState.ACTIVE_NEW.value if activate else TakeoverState.EVICTION_CONFIRMED.value)
        )
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE telephony_stream_reservations SET "
                    "takeover_state = ?, pending_eviction_identities = '[]', "
                    "eviction_confirmed_at = COALESCE(eviction_confirmed_at, ?), eviction_last_error = NULL "
                    "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? "
                    "AND owner_id = ? AND fencing_generation = ? AND state = 'ACTIVE' AND lease_expires_at > ? "
                    "AND takeover_state IN ('TAKEOVER_PENDING', 'EVICTION_REQUESTED', 'EVICTION_CONFIRMED', 'SFU_OLD_GENERATION_FENCED')",
                    (target_state, now, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation), now),
                )
                if cur.rowcount == 0:
                    return False, None, "EVICTION_CONFIRM_NOT_ELIGIBLE"
                row = conn.execute(
                    "SELECT * FROM telephony_stream_reservations WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                    (tenant_id, clean_carrier, call_sid),
                ).fetchone()
                return True, _row_to_stream_reservation(row), None
        except Exception as exc:
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def advance_stream_takeover_state(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: int,
        target_state: str,
        allowed_from_states: Optional[Tuple[str, ...]] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        allowed = allowed_from_states or (
            TakeoverState.TAKEOVER_PENDING.value,
            TakeoverState.EVICTION_REQUESTED.value,
            TakeoverState.EVICTION_CONFIRMED.value,
            TakeoverState.SFU_OLD_GENERATION_FENCED.value,
            TakeoverState.CARRIER_OLD_SESSION_CLOSED.value,
            TakeoverState.EDGE_NEW_SESSION_RESERVED.value,
            TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED.value,
            TakeoverState.ACTIVE_NEW.value,
        )
        placeholders = ",".join("?" for _ in allowed)
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    f"UPDATE telephony_stream_reservations SET takeover_state = ? "
                    f"WHERE tenant_id = ? AND carrier = ? AND call_sid = ? "
                    f"AND owner_id = ? AND fencing_generation = ? AND state = 'ACTIVE' AND lease_expires_at > ? "
                    f"AND takeover_state IN ({placeholders})",
                    (target_state, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation), now, *allowed),
                )
                if cur.rowcount == 0:
                    return False, None, f"TAKEOVER_TRANSITION_REJECTED:{target_state}"
                row = conn.execute(
                    "SELECT * FROM telephony_stream_reservations WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                    (tenant_id, clean_carrier, call_sid),
                ).fetchone()
                return True, _row_to_stream_reservation(row), None
        except Exception as exc:
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def record_edge_audit_event(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: Optional[str],
        fencing_generation: Optional[int],
        event_type: str,
        detail: str,
    ) -> None:
        now = time.time()
        safe_detail = redact_exception_message(Exception(str(detail or "")))[:240]
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute(
                    "INSERT INTO carrier_edge_audit_events "
                    "(tenant_id, carrier, call_sid, edge_session_id, fencing_generation, event_type, detail, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (tenant_id, carrier.strip().lower(), call_sid, edge_session_id, fencing_generation, event_type[:64], safe_detail, now),
                )
        except Exception:
            pass

    def get_edge_audit_events(self, tenant_id: str, carrier: str, call_sid: str) -> List[Dict[str, Any]]:
        with self._lock, self._get_connection() as conn:
            rows = conn.execute(
                "SELECT event_type, edge_session_id, fencing_generation, detail, created_at "
                "FROM carrier_edge_audit_events WHERE tenant_id = ? AND carrier = ? AND call_sid = ? ORDER BY audit_id ASC",
                (tenant_id, carrier.strip().lower(), call_sid),
            ).fetchall()
            return [dict(r) for r in rows]

    def acquire_edge_session(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: str,
        edge_node_id: str,
        owner_worker_id: str,
        fencing_generation: int,
        ttl_sec: float = 60.0,
    ) -> Tuple[bool, Optional[EdgeSessionRecord], Optional[str]]:
        now = time.time()
        exp = now + ttl_sec
        clean_carrier = carrier.strip().lower()
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute(
                    "SELECT * FROM carrier_edge_sessions WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                    (tenant_id, clean_carrier, call_sid),
                ).fetchone()
                if existing:
                    ex_gen = int(existing["fencing_generation"])
                    if ex_gen > int(fencing_generation):
                        return False, None, "STALE_EDGE_GENERATION"
                    if ex_gen == int(fencing_generation) and existing["state"] == "ACTIVE":
                        if existing["edge_session_id"] == edge_session_id:
                            return True, _row_to_edge_session(existing), None
                        return False, None, "EDGE_SESSION_ALREADY_EXISTS_FOR_GENERATION"
                    if existing["state"] == "ACTIVE" and bool(existing["socket_open"]):
                        return False, None, "CARRIER_OLD_SOCKET_NOT_CONFIRMED_CLOSED"
                prev_sid = existing["edge_session_id"] if existing else None
                prev_node = existing["edge_node_id"] if existing else None
                prev_gen = int(existing["fencing_generation"]) if existing else None
                conn.execute(
                    """
                    INSERT INTO carrier_edge_sessions (
                        tenant_id, carrier, call_sid, edge_session_id, edge_node_id, owner_worker_id,
                        fencing_generation, state, takeover_state, socket_open, socket_closed_at,
                        created_at, lease_expires_at, updated_at, revoked_at, revoked_reason,
                        prev_edge_session_id, prev_edge_node_id, prev_fencing_generation, pending_revocations
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', 'EDGE_NEW_SESSION_RESERVED', 1, NULL, ?, ?, ?, NULL, NULL, ?, ?, ?, '[]')
                    ON CONFLICT (tenant_id, carrier, call_sid) DO UPDATE SET
                        edge_session_id = excluded.edge_session_id,
                        edge_node_id = excluded.edge_node_id,
                        owner_worker_id = excluded.owner_worker_id,
                        fencing_generation = excluded.fencing_generation,
                        state = 'ACTIVE',
                        takeover_state = 'EDGE_NEW_SESSION_RESERVED',
                        socket_open = 1,
                        socket_closed_at = NULL,
                        lease_expires_at = excluded.lease_expires_at,
                        updated_at = excluded.updated_at,
                        revoked_at = NULL,
                        revoked_reason = NULL,
                        prev_edge_session_id = excluded.prev_edge_session_id,
                        prev_edge_node_id = excluded.prev_edge_node_id,
                        prev_fencing_generation = excluded.prev_fencing_generation
                    """,
                    (
                        tenant_id, clean_carrier, call_sid, edge_session_id, edge_node_id, owner_worker_id,
                        int(fencing_generation), now, exp, now, prev_sid, prev_node, prev_gen,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM carrier_edge_sessions WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                    (tenant_id, clean_carrier, call_sid),
                ).fetchone()
                return True, _row_to_edge_session(row), None
        except Exception as exc:
            return False, None, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def renew_edge_session(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: str,
        owner_worker_id: str,
        fencing_generation: int,
        ttl_sec: float = 60.0,
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE carrier_edge_sessions SET lease_expires_at = ?, updated_at = ? "
                    "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? "
                    "AND edge_session_id = ? AND owner_worker_id = ? AND fencing_generation = ? "
                    "AND state = 'ACTIVE' AND socket_open = 1 AND lease_expires_at > ?",
                    (now + ttl_sec, now, tenant_id, clean_carrier, call_sid, edge_session_id, owner_worker_id, int(fencing_generation), now),
                )
                return (True, None) if cur.rowcount > 0 else (False, "EDGE_SESSION_SUPERSEDED_OR_CLOSED")
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def mark_edge_socket_closed(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: str,
        reason: str = "REVOKED",
        closed_at: Optional[float] = None,
    ) -> Tuple[bool, Optional[str]]:
        now = closed_at or time.time()
        clean_carrier = carrier.strip().lower()
        safe_reason = redact_exception_message(Exception(str(reason or "REVOKED")))[:120]
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE carrier_edge_sessions SET state = 'CLOSED', socket_open = 0, "
                    "socket_closed_at = COALESCE(socket_closed_at, ?), revoked_at = COALESCE(revoked_at, ?), "
                    "revoked_reason = COALESCE(revoked_reason, ?), updated_at = ? "
                    "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? AND edge_session_id = ?",
                    (now, now, safe_reason, now, tenant_id, clean_carrier, call_sid, edge_session_id),
                )
                return (True, None) if cur.rowcount > 0 else (False, "EDGE_SESSION_MISMATCH")
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def get_edge_session(self, tenant_id: str, carrier: str, call_sid: str) -> Optional[EdgeSessionRecord]:
        with self._lock, self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM carrier_edge_sessions WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                (tenant_id, carrier.strip().lower(), call_sid),
            ).fetchone()
            return _row_to_edge_session(row) if row else None

    def validate_edge_session(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: str,
        worker_id: str,
        expected_generation: int,
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self._lock, self._get_connection() as conn:
                row = conn.execute(
                    "SELECT * FROM carrier_edge_sessions WHERE tenant_id = ? AND carrier = ? AND call_sid = ?",
                    (tenant_id, clean_carrier, call_sid),
                ).fetchone()
                if not row:
                    return False, "EDGE_SESSION_MISSING"
                if row["state"] != "ACTIVE" or not bool(row["socket_open"]):
                    return False, f"EDGE_SESSION_NOT_ACTIVE:{row['state']}"
                if float(row["lease_expires_at"]) <= now:
                    return False, "EDGE_SESSION_EXPIRED"
                if row["edge_session_id"] != edge_session_id:
                    return False, "EDGE_SESSION_ID_MISMATCH"
                if row["owner_worker_id"] != worker_id:
                    return False, "EDGE_WORKER_MISMATCH"
                if int(row["fencing_generation"]) != int(expected_generation):
                    return False, "STALE_EDGE_GENERATION"
                return True, None
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def record_edge_authorization(
        self,
        tenant_id: str,
        nonce: str,
        *,
        edge_session_id: str,
        carrier: str,
        call_sid: str,
        fencing_generation: int,
        worker_id: str,
        expires_at: float,
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute(
                    "INSERT INTO carrier_edge_authorizations "
                    "(tenant_id, nonce, edge_session_id, carrier, call_sid, fencing_generation, worker_id, issued_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (tenant_id, nonce, edge_session_id, carrier.strip().lower(), call_sid, int(fencing_generation), worker_id, now, float(expires_at)),
                )
            self.record_edge_audit_event(
                tenant_id, carrier, call_sid, edge_session_id=edge_session_id, fencing_generation=fencing_generation,
                event_type="EDGE_AUTH_ISSUED", detail=f"worker={worker_id}",
            )
            return True, None
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def consume_edge_authorization(
        self,
        tenant_id: str,
        nonce: str,
        *,
        edge_session_id: str,
        carrier: str,
        call_sid: str,
        fencing_generation: int,
        worker_id: str,
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    "UPDATE carrier_edge_authorizations SET consumed_at = ? "
                    "WHERE tenant_id = ? AND nonce = ? AND edge_session_id = ? AND carrier = ? "
                    "AND call_sid = ? AND fencing_generation = ? AND worker_id = ? "
                    "AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > ?",
                    (now, tenant_id, nonce, edge_session_id, clean_carrier, call_sid, int(fencing_generation), worker_id, now),
                )
                ok = cur.rowcount > 0
            self.record_edge_audit_event(
                tenant_id, clean_carrier, call_sid, edge_session_id=edge_session_id, fencing_generation=fencing_generation,
                event_type="EDGE_AUTH_CONSUMED" if ok else "EDGE_AUTH_REJECTED",
                detail="consumed" if ok else "replay_or_expired_or_revoked",
            )
            return (True, None) if ok else (False, "EDGE_AUTH_INVALID_OR_REPLAYED")
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def revoke_edge_authorizations(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        below_generation: Optional[int] = None,
    ) -> int:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self._lock, self._get_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                if below_generation is not None:
                    cur = conn.execute(
                        "UPDATE carrier_edge_authorizations SET revoked_at = COALESCE(revoked_at, ?) "
                        "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? AND fencing_generation < ? AND revoked_at IS NULL",
                        (now, tenant_id, clean_carrier, call_sid, int(below_generation)),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE carrier_edge_authorizations SET revoked_at = COALESCE(revoked_at, ?) "
                        "WHERE tenant_id = ? AND carrier = ? AND call_sid = ? AND revoked_at IS NULL",
                        (now, tenant_id, clean_carrier, call_sid),
                    )
                return int(cur.rowcount or 0)
        except Exception:
            return 0


class PostgresTelephonyRepository(BaseTelephonyRepository):
    """Production-grade PostgreSQL repository enforcing row-level locking, strict schema, and ACID transactions."""

    def __init__(
        self,
        conninfo: Optional[str] = None,
        pool_min_size: Optional[int] = None,
        pool_max_size: Optional[int] = None,
        pool_timeout: Optional[float] = None,
        use_pool: bool = True,
        init_schema: bool = False,
        app_role: str = "nexus_app",
        enforce_runtime_identity: bool = True,
        maintenance_conninfo: Optional[str] = None,
        crypto_engine: Optional[EnvelopeEncryptionEngine] = None,
        master_kek: Optional[bytes] = None,
        kek_version: str = "v1",
        kms_provider: Optional[KMSProvider] = None,
        wrapped_master_kek: Optional[bytes] = None,
        kms_key_resource_id: Optional[str] = None,
    ):
        if psycopg is None:
            raise RuntimeError("psycopg is required for PostgresTelephonyRepository")
        self.conninfo = conninfo or get_runtime_db_url()
        self.redacted_conninfo = redact_db_url(self.conninfo)
        self.maintenance_conninfo = maintenance_conninfo or get_maintenance_db_url()
        self.use_pool = use_pool
        self.pool_min_size = pool_min_size if pool_min_size is not None else int(os.getenv("NEXUS_PG_POOL_MIN", "5"))
        self.pool_max_size = pool_max_size if pool_max_size is not None else int(os.getenv("NEXUS_PG_POOL_MAX", "30"))
        self.pool_timeout = pool_timeout if pool_timeout is not None else float(os.getenv("NEXUS_PG_POOL_TIMEOUT", "10.0"))
        self.app_role = os.getenv("NEXUS_DB_APP_ROLE", app_role)
        self._pool: Optional[ConnectionPool] = None

        if crypto_engine is not None:
            self.crypto: Optional[EnvelopeEncryptionEngine] = crypto_engine
        elif master_kek is not None or kms_provider is not None or os.getenv("NEXUS_MASTER_KEK"):
            self.crypto = EnvelopeEncryptionEngine(
                master_kek=master_kek,
                kek_version=kek_version,
                kms_provider=kms_provider,
                wrapped_master_kek=wrapped_master_kek,
                kms_key_resource_id=kms_key_resource_id,
            )
        else:
            self.crypto = None

        if init_schema:
            raise DatabaseMigrationError(
                "Runtime PostgresTelephonyRepository cannot execute DDL migrations (init_schema=True is forbidden). "
                "Use src.core.schema_migrations.apply_schema_migrations() with migration credentials."
            )

        if enforce_runtime_identity:
            self.assert_runtime_identity()

        pool = None
        try:
            if use_pool and ConnectionPool is not None:
                pool = ConnectionPool(
                    self.conninfo,
                    min_size=self.pool_min_size,
                    max_size=self.pool_max_size,
                    timeout=self.pool_timeout,
                    max_lifetime=1800.0,
                    max_idle=300.0,
                    reconnect_timeout=30.0,
                    check=ConnectionPool.check_connection,
                    open=True,
                    kwargs={"autocommit": False, "row_factory": dict_row, "prepare_threshold": None},
                )
                pool.wait(timeout=self.pool_timeout)
                self._pool = pool
            else:
                with psycopg.connect(self.conninfo) as _:
                    pass
        except Exception as exc:
            if pool is not None:
                try:
                    pool.close()
                except Exception:
                    pass
            self._pool = None
            raise RuntimeDatabaseIdentityError(
                f"Telephony repository connection initialization failed ({self.redacted_conninfo}): "
                f"{redact_exception_message(exc)}"
            ) from exc

    def __repr__(self) -> str:
        return f"<PostgresTelephonyRepository uri={self.redacted_conninfo!r} app_role={self.app_role!r}>"

    def assert_runtime_identity(self) -> None:
        """Verifies that the connected database role conforms strictly to unprivileged runtime contract."""
        try:
            with psycopg.connect(self.conninfo) as conn:
                verify_runtime_identity(conn)
        except RuntimeDatabaseIdentityError:
            raise
        except Exception as exc:
            raise RuntimeDatabaseIdentityError(
                f"Telephony runtime identity verification failed ({self.redacted_conninfo}): "
                f"{redact_exception_message(exc)}"
            ) from exc

    def _get_connection(self) -> psycopg.Connection:
        return psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)

    @contextmanager
    def _connection(self):
        # Support monkey-patching of _get_connection (e.g. fault injection testing)
        if "_get_connection" in self.__dict__ or self._get_connection.__func__ is not PostgresTelephonyRepository._get_connection:
            conn = self._get_connection()
            try:
                yield conn
            finally:
                if hasattr(conn, "closed") and not conn.closed:
                    conn.close()
        elif self._pool is not None:
            with self._pool.connection() as conn:
                yield conn
        else:
            conn = psycopg.connect(self.conninfo, autocommit=False, row_factory=dict_row)
            try:
                yield conn
            finally:
                if hasattr(conn, "closed") and not conn.closed:
                    conn.close()

    @contextmanager
    def tenant_context(self, tenant_id: str):
        """
        Enforces least-privileged application role and Row-Level Security for a specific tenant.
        Applies app.current_tenant_id within an explicit transaction.
        Cleanses session state on exit via RESET ALL.
        """
        if not tenant_id or not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("A non-empty authenticated tenant_id is required for database operations.")

        with self._connection() as conn:
            try:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (tenant_id,))
                        yield cur
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                try:
                    with conn.cursor() as cur:
                        cur.execute("RESET ALL;")
                        conn.commit()
                except Exception:
                    pass

    @contextmanager
    def privileged_service_context(self, service_name: str, maintenance_conninfo: Optional[str] = None):
        """
        Audited privileged context for platform-level maintenance daemons (e.g. stale lock cleanup).
        Requires dedicated nexus_maintenance credentials. Cleanses state on exit via RESET ALL.
        """
        maint_conn = maintenance_conninfo or self.maintenance_conninfo or get_maintenance_db_url(required=True)
        from src.core.db_config import assert_scratch_db_marker_on_connection, validate_test_db_url_if_destructive

        maint_conn, is_destructive_test = validate_test_db_url_if_destructive(
            maint_conn, label="NEXUS_DB_TEST_MAINT_URL"
        )
        logger.info(f"AUDIT: Entering privileged service context for '{service_name}'")
        try:
            conn = psycopg.connect(maint_conn, autocommit=False, row_factory=dict_row)
        except Exception as exc:
            raise MaintenanceAuthorizationError(
                f"Telephony maintenance connection failed for '{service_name}' ({redact_db_url(maint_conn)}): "
                f"{redact_exception_message(exc)}"
            ) from exc
        try:
            if is_destructive_test:
                assert_scratch_db_marker_on_connection(conn)
            verify_maintenance_identity(conn)
            with conn.transaction():
                with conn.cursor() as cur:
                    yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            try:
                with conn.cursor() as cur:
                    cur.execute("RESET ALL;")
                    conn.commit()
            except Exception:
                pass
            conn.close()
            logger.info(f"AUDIT: Exited privileged service context for '{service_name}'")

    def health_check(self) -> bool:
        """Actively verifies Postgres runtime connectivity."""
        try:
            with self._connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 AS ok;")
                    row = cur.fetchone()
                    if row is None:
                        return False
                    val = row["ok"] if isinstance(row, dict) else row[0]
                    return val == 1
        except Exception:
            return False

    def close(self) -> None:
        """Gracefully drains and closes the connection pool."""
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    @property
    def pool_stats(self) -> Dict[str, Any]:
        """Returns connection pool metrics if pooling is active."""
        if self._pool is not None:
            return self._pool.get_stats()
        return {}

    def acquire_recipient_lock(
        self, tenant_id: str, recipient_number: str, idempotency_key: str, ttl_seconds: float = 300.0
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        clean_num = recipient_number.strip().replace(" ", "").replace("-", "")
        expires = now + ttl_seconds

        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    "SELECT idempotency_key, expires_at FROM telephony_recipient_locks WHERE tenant_id = %s AND recipient_number = %s FOR UPDATE",
                    (tenant_id, clean_num),
                )
                row = cur.fetchone()
                if row:
                    existing_key = row["idempotency_key"]
                    existing_expiry = row["expires_at"]
                    if existing_expiry > now:
                        if existing_key == idempotency_key:
                            return True, None
                        return (
                            False,
                            f"ACTIVE_CALL_IN_FLIGHT: A call to recipient '{recipient_number}' is already in flight "
                            f"(lock expires in {existing_expiry - now:.1f}s). Simultaneous dialing blocked.",
                        )
                    else:
                        cur.execute(
                            "UPDATE telephony_recipient_locks SET idempotency_key = %s, acquired_at = %s, expires_at = %s "
                            "WHERE tenant_id = %s AND recipient_number = %s",
                            (idempotency_key, now, expires, tenant_id, clean_num),
                        )
                        return True, None

                cur.execute(
                    """
                    INSERT INTO telephony_recipient_locks (tenant_id, recipient_number, idempotency_key, acquired_at, expires_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, recipient_number) DO NOTHING
                    RETURNING recipient_number;
                    """,
                    (tenant_id, clean_num, idempotency_key, now, expires),
                )
                inserted = cur.fetchone()
                if not inserted:
                    return (
                        False,
                        f"ACTIVE_CALL_IN_FLIGHT: A call to recipient '{recipient_number}' is already in flight. Simultaneous dialing blocked.",
                    )
                return True, None
        except Exception as e:
            logger.error("Failed to acquire recipient lock in Postgres: %s", e)
            return False, f"DATABASE_ERROR: {str(e)}"

    def release_recipient_lock(self, tenant_id: str, recipient_number: str, idempotency_key: str) -> bool:
        clean_num = recipient_number.strip().replace(" ", "").replace("-", "")
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "DELETE FROM telephony_recipient_locks WHERE tenant_id = %s AND recipient_number = %s AND idempotency_key = %s",
                (tenant_id, clean_num, idempotency_key),
            )
            return cur.rowcount > 0

    def register_idempotency_dispatch(
        self, tenant_id: str, idempotency_key: str, carrier: str, to_number: str
    ) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
        now = time.time()
        clean_num = to_number.strip().replace(" ", "").replace("-", "")

        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    "SELECT status, reconciled, carrier_call_sid FROM telephony_idempotency_records "
                    "WHERE tenant_id = %s AND idempotency_key = %s FOR UPDATE",
                    (tenant_id, idempotency_key),
                )
                existing = cur.fetchone()
                if existing:
                    status = existing["status"]
                    reconciled = bool(existing["reconciled"])
                    if status in (DispatchStatus.PENDING.value, DispatchStatus.DISPATCHED.value, DispatchStatus.PENDING, DispatchStatus.DISPATCHED):
                        return False, f"DUPLICATE_IDEMPOTENCY_KEY: Dispatch '{idempotency_key}' is already active.", dict(existing)
                    if (status == DispatchStatus.AMBIGUOUS_TIMEOUT.value or status == DispatchStatus.AMBIGUOUS_TIMEOUT) and not reconciled:
                        return (
                            False,
                            f"RECONCILIATION_REQUIRED: Previous dispatch for key '{idempotency_key}' timed out "
                            "with ambiguous outcome. Must reconcile carrier state before re-dispatching.",
                            dict(existing),
                        )
                    cur.execute(
                        "UPDATE telephony_idempotency_records SET carrier = %s, to_number = %s, status = %s, created_at = %s, reconciled = FALSE, reconciliation_notes = NULL "
                        "WHERE tenant_id = %s AND idempotency_key = %s",
                        (carrier, clean_num, DispatchStatus.PENDING.value, now, tenant_id, idempotency_key),
                    )
                    return True, None, None

                cur.execute(
                    """
                    INSERT INTO telephony_idempotency_records 
                    (tenant_id, idempotency_key, carrier, to_number, status, created_at, reconciled) 
                    VALUES (%s, %s, %s, %s, %s, %s, FALSE)
                    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                    RETURNING idempotency_key;
                    """,
                    (tenant_id, idempotency_key, carrier, clean_num, DispatchStatus.PENDING.value, now),
                )
                inserted = cur.fetchone()
                if not inserted:
                    cur.execute(
                        "SELECT status, reconciled, carrier_call_sid FROM telephony_idempotency_records WHERE tenant_id = %s AND idempotency_key = %s",
                        (tenant_id, idempotency_key),
                    )
                    row = cur.fetchone()
                    return False, f"DUPLICATE_IDEMPOTENCY_KEY: Dispatch '{idempotency_key}' is already active.", dict(row) if row else None
                return True, None, None
        except Exception as e:
            logger.error("Failed to register idempotency dispatch: %s", e)
            return False, f"DATABASE_ERROR: {str(e)}", None

    def record_dispatch_result(
        self,
        tenant_id: str,
        idempotency_key: str,
        status: DispatchStatus,
        carrier_call_sid: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> None:
        reconciled = True if status in (DispatchStatus.DISPATCHED, DispatchStatus.COMPLETED, DispatchStatus.FAILED) else False
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "UPDATE telephony_idempotency_records SET status = %s, carrier_call_sid = %s, reconciled = %s, reconciliation_notes = %s "
                "WHERE tenant_id = %s AND idempotency_key = %s",
                (status.value, carrier_call_sid, reconciled, notes, tenant_id, idempotency_key),
            )

    def record_webhook_event(
        self, tenant_id: str, event_id: str, carrier: str, payload_hash: str
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    INSERT INTO telephony_webhook_events (tenant_id, event_id, carrier, payload_hash, received_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (tenant_id, event_id) DO NOTHING
                    RETURNING event_id
                    """,
                    (tenant_id, event_id, carrier, payload_hash, now),
                )
                inserted = cur.fetchone()
                if not inserted:
                    return False, f"DUPLICATE_WEBHOOK_EVENT: Webhook identifier '{event_id}' has already been processed."
                return True, None
        except Exception as e:
            logger.error("Failed to record webhook event in Postgres: %s", e)
            return False, f"DATABASE_ERROR: {str(e)}"

    def reconcile_ambiguous_call(
        self, tenant_id: str, idempotency_key: str, confirmed_carrier_status: str, carrier_call_sid: Optional[str] = None
    ) -> Tuple[bool, str]:
        status_lower = confirmed_carrier_status.lower()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT to_number FROM telephony_idempotency_records WHERE tenant_id = %s AND idempotency_key = %s FOR UPDATE",
                (tenant_id, idempotency_key),
            )
            record = cur.fetchone()
            if not record:
                return False, f"Unknown idempotency key '{idempotency_key}' for tenant '{tenant_id}'."

            to_number = record["to_number"]
            if status_lower in ("initiated", "ringing", "in-progress", "completed", "answered"):
                new_status = DispatchStatus.DISPATCHED.value
                notes = f"Reconciled: Carrier verified call dialed ({status_lower})."
                cur.execute(
                    "UPDATE telephony_idempotency_records SET status = %s, carrier_call_sid = %s, reconciled = TRUE, reconciliation_notes = %s "
                    "WHERE tenant_id = %s AND idempotency_key = %s",
                    (new_status, carrier_call_sid, notes, tenant_id, idempotency_key),
                )
                return True, f"Reconciled: Carrier established call with SID {carrier_call_sid}."
            else:
                new_status = DispatchStatus.FAILED.value
                notes = f"Reconciled: Carrier verified call never established ({status_lower})."
                cur.execute(
                    "UPDATE telephony_idempotency_records SET status = %s, reconciled = TRUE, reconciliation_notes = %s "
                    "WHERE tenant_id = %s AND idempotency_key = %s",
                    (new_status, notes, tenant_id, idempotency_key),
                )
                cur.execute(
                    "DELETE FROM telephony_recipient_locks WHERE tenant_id = %s AND recipient_number = %s",
                    (tenant_id, to_number),
                )
                return True, "Reconciled: Verified call never placed. Recipient lock released safely."

    def recover_stale_locks(self, current_time: Optional[float] = None, tenant_id: Optional[str] = None) -> int:
        now = current_time or time.time()
        if tenant_id:
            with self.tenant_context(tenant_id) as cur:
                cur.execute("DELETE FROM telephony_recipient_locks WHERE expires_at < %s", (now,))
                recovered = cur.rowcount
                cur.execute(
                    """
                    INSERT INTO nexus_maintenance_audit_log
                    (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        "telephony_stale_lock_recovery_daemon",
                        "tenant_stale_lock_recovery",
                        tenant_id,
                        recovered,
                        "SUCCESS",
                        json.dumps({"recovered_count": recovered, "threshold": now}),
                        now,
                    ),
                )
        else:
            with self.privileged_service_context("telephony_stale_lock_recovery_daemon") as cur:
                cur.execute("DELETE FROM telephony_recipient_locks WHERE expires_at < %s", (now,))
                recovered = cur.rowcount
                cur.execute(
                    """
                    INSERT INTO nexus_maintenance_audit_log
                    (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        "telephony_stale_lock_recovery_daemon",
                        "cross_tenant_stale_lock_recovery",
                        None,
                        recovered,
                        "SUCCESS",
                        json.dumps({"recovered_count": recovered, "threshold": now}),
                        now,
                    ),
                )
        if recovered > 0:
            logger.warning("Recovered %d expired/stale recipient locks after worker crash.", recovered)
        return recovered

    def _require_crypto(self) -> EnvelopeEncryptionEngine:
        if self.crypto is None:
            raise InvalidKeyError(
                "Telephony repository lacks EnvelopeEncryptionEngine / KMS configuration (failing closed)."
            )
        return self.crypto

    def store_telephony_credential(
        self,
        tenant_id: str,
        carrier: str,
        account_sid: str,
        auth_token: str,
        caller_id: str,
        api_key: Optional[str] = None,
        config_json: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Encrypts telephony auth_token and api_key using AES-256-GCM nexcred:v2 with canonical
        AAD binding (tenant_id, telephony, carrier, field). Writes NULL to legacy plaintext `api_key`.
        """
        crypto = self._require_crypto()
        clean_carrier = carrier.strip().lower()
        now = time.time()

        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT wrapped_dek, kek_version FROM telephony_tenant_credentials WHERE tenant_id = %s AND carrier = %s;",
                (tenant_id, clean_carrier),
            )
            existing = cur.fetchone()
            if existing and existing["wrapped_dek"]:
                dek = crypto.unwrap_dek(existing["wrapped_dek"])
                wrapped_dek = existing["wrapped_dek"]
                kek_ver = existing["kek_version"] or crypto.current_kek_version
            else:
                dek = crypto.generate_tenant_dek()
                kek_ver = crypto.current_kek_version
                wrapped_dek = crypto.wrap_dek(dek, version=kek_ver)

            enc_auth = crypto.encrypt_credential(
                auth_token,
                dek,
                CredentialContext(tenant_id=tenant_id, domain="telephony", provider=clean_carrier, field="auth_token"),
            )
            enc_api_key = (
                crypto.encrypt_credential(
                    api_key,
                    dek,
                    CredentialContext(tenant_id=tenant_id, domain="telephony", provider=clean_carrier, field="api_key"),
                )
                if api_key is not None
                else None
            )

            cur.execute(
                """
                INSERT INTO telephony_tenant_credentials
                (tenant_id, carrier, account_sid, auth_token_encrypted, api_key, api_key_encrypted,
                 wrapped_dek, kek_version, key_schema_version, caller_id, config_json, updated_at)
                VALUES (%s, %s, %s, %s, NULL, %s, %s, %s, 'v2', %s, %s, %s)
                ON CONFLICT (tenant_id, carrier) DO UPDATE SET
                    account_sid = EXCLUDED.account_sid,
                    auth_token_encrypted = EXCLUDED.auth_token_encrypted,
                    api_key = NULL,
                    api_key_encrypted = EXCLUDED.api_key_encrypted,
                    wrapped_dek = EXCLUDED.wrapped_dek,
                    kek_version = EXCLUDED.kek_version,
                    key_schema_version = 'v2',
                    caller_id = EXCLUDED.caller_id,
                    config_json = EXCLUDED.config_json,
                    updated_at = EXCLUDED.updated_at;
                """,
                (
                    tenant_id,
                    clean_carrier,
                    account_sid,
                    enc_auth,
                    enc_api_key,
                    wrapped_dek,
                    kek_ver,
                    caller_id,
                    json.dumps(config_json or {}),
                    now,
                ),
            )

    def get_telephony_credential(self, tenant_id: str, carrier: str) -> Optional[Dict[str, Any]]:
        """Retrieves and decrypts tenant carrier credentials strictly under RLS."""
        crypto = self._require_crypto()
        clean_carrier = carrier.strip().lower()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT account_sid, auth_token_encrypted, api_key_encrypted, wrapped_dek,
                       kek_version, key_schema_version, caller_id, config_json, updated_at
                FROM telephony_tenant_credentials
                WHERE tenant_id = %s AND carrier = %s;
                """,
                (tenant_id, clean_carrier),
            )
            row = cur.fetchone()
            if not row:
                return None
            if not row["wrapped_dek"]:
                raise InvalidKeyError(f"Telephony credential for tenant '{tenant_id}' lacks wrapped_dek.")
            dek = crypto.unwrap_dek(row["wrapped_dek"])
            auth_token = crypto.decrypt_credential(
                row["auth_token_encrypted"],
                dek,
                CredentialContext(tenant_id=tenant_id, domain="telephony", provider=clean_carrier, field="auth_token"),
            )
            api_key_plain = (
                crypto.decrypt_credential(
                    row["api_key_encrypted"],
                    dek,
                    CredentialContext(tenant_id=tenant_id, domain="telephony", provider=clean_carrier, field="api_key"),
                )
                if row["api_key_encrypted"]
                else None
            )
            cfg = row["config_json"]
            if isinstance(cfg, str):
                cfg = json.loads(cfg or "{}")
            return {
                "tenant_id": tenant_id,
                "carrier": clean_carrier,
                "account_sid": row["account_sid"],
                "auth_token": auth_token,
                "api_key": api_key_plain,
                "caller_id": row["caller_id"],
                "config_json": cfg or {},
                "kek_version": row["kek_version"],
                "key_schema_version": row["key_schema_version"],
                "updated_at": row["updated_at"],
            }

    def get_telephony_credential_metadata(self, tenant_id: str, carrier: str) -> Optional[Dict[str, Any]]:
        """Returns non-secret carrier metadata only."""
        clean_carrier = carrier.strip().lower()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT carrier, account_sid, caller_id, kek_version, key_schema_version,
                       (api_key_encrypted IS NOT NULL) AS has_api_key, updated_at
                FROM telephony_tenant_credentials
                WHERE tenant_id = %s AND carrier = %s;
                """,
                (tenant_id, clean_carrier),
            )
            row = cur.fetchone()
            if not row:
                return None
            return dict(row)

    def revoke_telephony_credential(self, tenant_id: str, carrier: str) -> bool:
        clean_carrier = carrier.strip().lower()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "DELETE FROM telephony_tenant_credentials WHERE tenant_id = %s AND carrier = %s;",
                (tenant_id, clean_carrier),
            )
            return cur.rowcount > 0

    def rotate_telephony_deks(
        self,
        old_version: str,
        new_version: str,
        new_kek: bytes,
        tenant_id: Optional[str] = None,
    ) -> int:
        """Re-wraps telephony_tenant_credentials DEKs cleanly without re-encrypting ciphertext."""
        crypto = self._require_crypto()
        crypto.add_kek(new_version, new_kek)
        re_wrapped = 0
        if tenant_id:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    "SELECT carrier, wrapped_dek FROM telephony_tenant_credentials WHERE kek_version = %s AND tenant_id = %s FOR UPDATE;",
                    (old_version, tenant_id),
                )
                for r in cur.fetchall():
                    dek = crypto.unwrap_dek(r["wrapped_dek"])
                    new_wrapped = crypto.wrap_dek(dek, version=new_version)
                    cur.execute(
                        "UPDATE telephony_tenant_credentials SET wrapped_dek = %s, kek_version = %s, updated_at = %s WHERE tenant_id = %s AND carrier = %s;",
                        (new_wrapped, new_version, time.time(), tenant_id, r["carrier"]),
                    )
                    re_wrapped += 1
        else:
            with self.privileged_service_context("telephony_dek_rotation") as cur:
                cur.execute(
                    "SELECT tenant_id, carrier, wrapped_dek FROM telephony_tenant_credentials WHERE kek_version = %s FOR UPDATE;",
                    (old_version,),
                )
                for r in cur.fetchall():
                    dek = crypto.unwrap_dek(r["wrapped_dek"])
                    new_wrapped = crypto.wrap_dek(dek, version=new_version)
                    cur.execute(
                        "UPDATE telephony_tenant_credentials SET wrapped_dek = %s, kek_version = %s, updated_at = %s WHERE tenant_id = %s AND carrier = %s;",
                        (new_wrapped, new_version, time.time(), r["tenant_id"], r["carrier"]),
                    )
                    re_wrapped += 1
        return re_wrapped

    def record_outbound_opt_out(self, tenant_id: str, recipient_number: str, reason: str = "USER_OPT_OUT") -> None:
        clean_num = recipient_number.strip().replace(" ", "").replace("-", "")
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                INSERT INTO telephony_outbound_opt_outs (tenant_id, recipient_number, reason, recorded_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (tenant_id, recipient_number) DO UPDATE SET reason = EXCLUDED.reason, recorded_at = EXCLUDED.recorded_at;
                """,
                (tenant_id, clean_num, reason, time.time()),
            )

    def is_recipient_opted_out(self, tenant_id: str, recipient_number: str) -> bool:
        clean_num = recipient_number.strip().replace(" ", "").replace("-", "")
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT 1 FROM telephony_outbound_opt_outs WHERE tenant_id = %s AND recipient_number = %s;",
                (tenant_id, clean_num),
            )
            return cur.fetchone() is not None

    def list_call_sessions(self, tenant_id: str) -> List[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT call_sid, carrier, direction, from_number, to_number, status, agent_id,
                       started_at, ended_at, recording_consent_state, recording_suppressed
                FROM telephony_call_sessions
                WHERE tenant_id = %s
                ORDER BY started_at DESC;
                """,
                (tenant_id,),
            )
            return [dict(r) for r in cur.fetchall()]

    def update_call_session_turn_history(
        self,
        tenant_id: str,
        call_sid: str,
        conversation_history: List[Dict[str, Any]],
    ) -> None:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                UPDATE telephony_call_sessions
                SET conversation_history = %s::jsonb
                WHERE tenant_id = %s AND call_sid = %s;
                """,
                (json.dumps(conversation_history), tenant_id, call_sid),
            )

    def update_call_session_consent(
        self,
        tenant_id: str,
        call_sid: str,
        consent_state: str,
        provenance: str,
        recording_suppressed: bool,
        erasure_requested_at: Optional[float] = None,
        retention_expires_at: Optional[float] = None,
    ) -> None:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                UPDATE telephony_call_sessions
                SET recording_consent_state = %s,
                    consent_provenance = %s,
                    recording_suppressed = %s,
                    recording_url = CASE WHEN %s THEN NULL ELSE recording_url END,
                    erasure_requested_at = COALESCE(%s, erasure_requested_at),
                    retention_expires_at = COALESCE(%s, retention_expires_at)
                WHERE tenant_id = %s AND call_sid = %s;
                """,
                (
                    consent_state,
                    provenance,
                    recording_suppressed,
                    recording_suppressed,
                    erasure_requested_at,
                    retention_expires_at,
                    tenant_id,
                    call_sid,
                ),
            )

    def save_call_session(self, session: CallSessionInfo) -> None:
        with self.tenant_context(session.tenant_id) as cur:
            cur.execute(
                """
                INSERT INTO telephony_call_sessions 
                (tenant_id, call_sid, carrier, direction, from_number, to_number, status, agent_id, started_at, ended_at, recording_url, media_stream_id, sip_target_uri, custom_metadata)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (tenant_id, call_sid) DO UPDATE SET
                    carrier = EXCLUDED.carrier,
                    direction = EXCLUDED.direction,
                    from_number = EXCLUDED.from_number,
                    to_number = EXCLUDED.to_number,
                    status = EXCLUDED.status,
                    agent_id = EXCLUDED.agent_id,
                    started_at = EXCLUDED.started_at,
                    ended_at = EXCLUDED.ended_at,
                    recording_url = EXCLUDED.recording_url,
                    media_stream_id = EXCLUDED.media_stream_id,
                    sip_target_uri = EXCLUDED.sip_target_uri,
                    custom_metadata = EXCLUDED.custom_metadata
                """,
                (
                    session.tenant_id,
                    session.call_sid,
                    session.carrier,
                    session.direction.value,
                    session.from_number,
                    session.to_number,
                    session.status.value,
                    session.agent_id,
                    session.started_at,
                    session.ended_at,
                    session.recording_url,
                    session.media_stream_id,
                    session.sip_target_uri,
                    json.dumps(session.custom_metadata),
                ),
            )

    def get_call_session(self, tenant_id: str, call_sid: str) -> Optional[CallSessionInfo]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                "SELECT * FROM telephony_call_sessions WHERE tenant_id = %s AND call_sid = %s",
                (tenant_id, call_sid),
            )
            row = cur.fetchone()
            if not row:
                return None
            metadata = row["custom_metadata"]
            if isinstance(metadata, str):
                metadata = json.loads(metadata or "{}")
            elif metadata is None:
                metadata = {}
            return CallSessionInfo(
                call_sid=row["call_sid"],
                carrier=row["carrier"],
                from_number=row["from_number"],
                to_number=row["to_number"],
                direction=CallDirection(row["direction"]),
                status=CallStatus(row["status"]),
                tenant_id=row["tenant_id"],
                agent_id=row["agent_id"],
                started_at=row["started_at"],
                ended_at=row["ended_at"],
                recording_url=row["recording_url"],
                media_stream_id=row["media_stream_id"],
                sip_target_uri=row["sip_target_uri"],
                custom_metadata=metadata,
            )

    def acquire_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        owner_id: Optional[str] = None,
        ttl_sec: float = 60.0,
        livekit_room: Optional[str] = None,
        require_takeover_eviction: Optional[bool] = None,
        isolate_rooms: bool = False,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive.")
        now = time.time()
        lease_exp = now + ttl_sec
        res_id = f"res-{uuid.uuid4().hex}"
        own_id = owner_id or f"owner-{uuid.uuid4().hex}"
        clean_carrier = carrier.strip().lower()
        target_room = (
            build_generation_isolated_room_name(tenant_id, clean_carrier, call_sid, 1)
            if isolate_rooms and not livekit_room
            else (livekit_room or build_livekit_room_name(tenant_id, call_sid)).strip()
        )
        init_ident = build_livekit_participant_identity(tenant_id, clean_carrier, call_sid, own_id, 1)
        req_ts = TakeoverState.TAKEOVER_PENDING.value if require_takeover_eviction is True else TakeoverState.ACTIVE_NEW.value
        iso_flag = 1 if isolate_rooms else 0
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    INSERT INTO telephony_stream_reservations (
                        tenant_id, carrier, call_sid, reservation_id, owner_id, fencing_generation,
                        livekit_room, participant_identity, takeover_state,
                        prev_owner_id, prev_fencing_generation, prev_participant_identity, prev_livekit_room,
                        pending_eviction_identities, eviction_requested_at, eviction_confirmed_at,
                        eviction_attempts, eviction_last_error,
                        state, created_at, lease_expires_at, last_heartbeat_at, released_at
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, 1,
                        %s, %s, 'ACTIVE_NEW',
                        NULL, NULL, NULL, NULL,
                        '[]', NULL, NULL,
                        0, NULL,
                        'ACTIVE', %s, %s, %s, NULL
                    )
                    ON CONFLICT (tenant_id, carrier, call_sid) DO UPDATE SET
                        reservation_id = EXCLUDED.reservation_id,
                        owner_id = EXCLUDED.owner_id,
                        fencing_generation = telephony_stream_reservations.fencing_generation + 1,
                        livekit_room = CASE
                            WHEN %s = 1 THEN (
                                'nxrm-' || substr(encode(sha256(convert_to(EXCLUDED.tenant_id, 'UTF8')), 'hex'), 1, 12)
                                || '-' || substr(encode(sha256(convert_to(
                                    EXCLUDED.tenant_id || '|' || EXCLUDED.carrier || '|' || EXCLUDED.call_sid, 'UTF8'
                                )), 'hex'), 1, 16)
                                || '-g' || ((telephony_stream_reservations.fencing_generation + 1)::text)
                            )
                            ELSE COALESCE(NULLIF(telephony_stream_reservations.livekit_room, ''), EXCLUDED.livekit_room)
                        END,
                        participant_identity = 'nx-' || CASE
                            WHEN EXCLUDED.carrier = 'twilio' THEN 'tw'
                            WHEN EXCLUDED.carrier = 'exotel' THEN 'ex'
                            ELSE 'lk'
                        END || '-' || substr(
                            encode(
                                sha256(convert_to(
                                    EXCLUDED.tenant_id || '|' || EXCLUDED.carrier || '|' || EXCLUDED.call_sid || '|'
                                    || EXCLUDED.owner_id || '|' || ((telephony_stream_reservations.fencing_generation + 1)::text),
                                    'UTF8'
                                )),
                                'hex'
                            ),
                            1, 16
                        ) || '-g' || ((telephony_stream_reservations.fencing_generation + 1)::text),
                        takeover_state = CASE
                            WHEN telephony_stream_reservations.state <> 'RELEASED'
                              OR COALESCE(telephony_stream_reservations.takeover_state, 'ACTIVE_NEW') <> 'ACTIVE_NEW'
                              OR COALESCE(NULLIF(telephony_stream_reservations.pending_eviction_identities, ''), '[]') <> '[]'
                              OR %s = 'TAKEOVER_PENDING'
                            THEN 'TAKEOVER_PENDING'
                            ELSE 'ACTIVE_NEW'
                        END,
                        prev_owner_id = CASE
                            WHEN telephony_stream_reservations.state <> 'RELEASED'
                              OR COALESCE(telephony_stream_reservations.takeover_state, 'ACTIVE_NEW') <> 'ACTIVE_NEW'
                              OR COALESCE(NULLIF(telephony_stream_reservations.pending_eviction_identities, ''), '[]') <> '[]'
                              OR %s = 'TAKEOVER_PENDING'
                            THEN telephony_stream_reservations.owner_id
                            ELSE NULL
                        END,
                        prev_fencing_generation = CASE
                            WHEN telephony_stream_reservations.state <> 'RELEASED'
                              OR COALESCE(telephony_stream_reservations.takeover_state, 'ACTIVE_NEW') <> 'ACTIVE_NEW'
                              OR COALESCE(NULLIF(telephony_stream_reservations.pending_eviction_identities, ''), '[]') <> '[]'
                              OR %s = 'TAKEOVER_PENDING'
                            THEN telephony_stream_reservations.fencing_generation
                            ELSE NULL
                        END,
                        prev_participant_identity = CASE
                            WHEN telephony_stream_reservations.state <> 'RELEASED'
                              OR COALESCE(telephony_stream_reservations.takeover_state, 'ACTIVE_NEW') <> 'ACTIVE_NEW'
                              OR COALESCE(NULLIF(telephony_stream_reservations.pending_eviction_identities, ''), '[]') <> '[]'
                              OR %s = 'TAKEOVER_PENDING'
                            THEN COALESCE(NULLIF(telephony_stream_reservations.participant_identity, ''),
                                'nx-' || CASE WHEN telephony_stream_reservations.carrier = 'twilio' THEN 'tw' WHEN telephony_stream_reservations.carrier = 'exotel' THEN 'ex' ELSE 'lk' END
                                || '-' || substr(encode(sha256(convert_to(
                                    telephony_stream_reservations.tenant_id || '|' || telephony_stream_reservations.carrier || '|' || telephony_stream_reservations.call_sid || '|' || telephony_stream_reservations.owner_id || '|' || (telephony_stream_reservations.fencing_generation::text), 'UTF8'
                                )), 'hex'), 1, 16) || '-g' || (telephony_stream_reservations.fencing_generation::text)
                            )
                            ELSE NULL
                        END,
                        prev_livekit_room = CASE
                            WHEN telephony_stream_reservations.state <> 'RELEASED'
                              OR COALESCE(telephony_stream_reservations.takeover_state, 'ACTIVE_NEW') <> 'ACTIVE_NEW'
                              OR COALESCE(NULLIF(telephony_stream_reservations.pending_eviction_identities, ''), '[]') <> '[]'
                              OR %s = 'TAKEOVER_PENDING'
                            THEN telephony_stream_reservations.livekit_room
                            ELSE NULL
                        END,
                        pending_eviction_identities = CASE
                            WHEN telephony_stream_reservations.state <> 'RELEASED'
                              OR COALESCE(telephony_stream_reservations.takeover_state, 'ACTIVE_NEW') <> 'ACTIVE_NEW'
                              OR COALESCE(NULLIF(telephony_stream_reservations.pending_eviction_identities, ''), '[]') <> '[]'
                              OR %s = 'TAKEOVER_PENDING'
                            THEN (
                                COALESCE(NULLIF(telephony_stream_reservations.pending_eviction_identities, '')::jsonb, '[]'::jsonb)
                                || jsonb_build_array(
                                    jsonb_build_object(
                                        'owner_id', telephony_stream_reservations.owner_id,
                                        'generation', telephony_stream_reservations.fencing_generation,
                                        'room', COALESCE(telephony_stream_reservations.livekit_room, ''),
                                        'identity', COALESCE(NULLIF(telephony_stream_reservations.participant_identity, ''),
                                            'nx-' || CASE WHEN telephony_stream_reservations.carrier = 'twilio' THEN 'tw' WHEN telephony_stream_reservations.carrier = 'exotel' THEN 'ex' ELSE 'lk' END
                                            || '-' || substr(encode(sha256(convert_to(
                                                telephony_stream_reservations.tenant_id || '|' || telephony_stream_reservations.carrier || '|' || telephony_stream_reservations.call_sid || '|' || telephony_stream_reservations.owner_id || '|' || (telephony_stream_reservations.fencing_generation::text), 'UTF8'
                                            )), 'hex'), 1, 16) || '-g' || (telephony_stream_reservations.fencing_generation::text)
                                        )
                                    )
                                )
                            )::text
                            ELSE '[]'
                        END,
                        eviction_requested_at = NULL,
                        eviction_confirmed_at = NULL,
                        eviction_attempts = 0,
                        eviction_last_error = NULL,
                        state = 'ACTIVE',
                        created_at = EXCLUDED.created_at,
                        lease_expires_at = EXCLUDED.lease_expires_at,
                        last_heartbeat_at = EXCLUDED.last_heartbeat_at,
                        released_at = NULL
                    WHERE telephony_stream_reservations.state <> 'ACTIVE'
                       OR telephony_stream_reservations.lease_expires_at <= %s
                    RETURNING tenant_id, carrier, call_sid, reservation_id, owner_id, fencing_generation,
                              livekit_room, participant_identity, takeover_state,
                              prev_owner_id, prev_fencing_generation, prev_participant_identity, prev_livekit_room,
                              pending_eviction_identities, eviction_requested_at, eviction_confirmed_at,
                              eviction_attempts, eviction_last_error,
                              state, created_at, lease_expires_at, last_heartbeat_at, released_at;
                    """,
                    (
                        tenant_id, clean_carrier, call_sid, res_id, own_id,
                        target_room, init_ident,
                        now, lease_exp, now,
                        iso_flag,
                        req_ts, req_ts, req_ts, req_ts, req_ts, req_ts,
                        now,
                    ),
                )
                row = cur.fetchone()
                if not row:
                    return (
                        False,
                        None,
                        f"STREAM_RESERVATION_CONFLICT: Active carrier session already owns ({tenant_id}, {clean_carrier}, {call_sid}).",
                    )
                return True, _row_to_stream_reservation(row, tenant_id=tenant_id, clean_carrier=clean_carrier), None
        except Exception as exc:
            logger.error("Durable stream reservation failed closed: %s", redact_exception_message(exc))
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def renew_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        ttl_sec: float = 60.0,
        expected_generation: Optional[int] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive.")
        now = time.time()
        new_exp = now + ttl_sec
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                ret_cols = (
                    "RETURNING tenant_id, carrier, call_sid, reservation_id, owner_id, fencing_generation, "
                    "livekit_room, participant_identity, takeover_state, prev_owner_id, prev_fencing_generation, "
                    "prev_participant_identity, pending_eviction_identities, eviction_requested_at, "
                    "eviction_confirmed_at, eviction_attempts, eviction_last_error, "
                    "state, created_at, lease_expires_at, last_heartbeat_at, released_at;"
                )
                if expected_generation is not None:
                    cur.execute(
                        f"""
                        UPDATE telephony_stream_reservations
                        SET lease_expires_at = %s, last_heartbeat_at = %s
                        WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                          AND owner_id = %s AND fencing_generation = %s
                          AND state = 'ACTIVE' AND lease_expires_at > %s
                        {ret_cols}
                        """,
                        (new_exp, now, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation), now),
                    )
                else:
                    cur.execute(
                        f"""
                        UPDATE telephony_stream_reservations
                        SET lease_expires_at = %s, last_heartbeat_at = %s
                        WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                          AND owner_id = %s AND state = 'ACTIVE' AND lease_expires_at > %s
                        {ret_cols}
                        """,
                        (new_exp, now, tenant_id, clean_carrier, call_sid, owner_id, now),
                    )
                row = cur.fetchone()
                if not row:
                    return False, None, "RESERVATION_NOT_ACTIVE_OR_SUPERSEDED"
                return True, _row_to_stream_reservation(row, tenant_id=tenant_id, clean_carrier=clean_carrier), None
        except Exception as exc:
            logger.error("Stream reservation renewal failed closed: %s", redact_exception_message(exc))
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def release_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: Optional[int] = None,
    ) -> bool:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                if expected_generation is not None:
                    cur.execute(
                        """
                        UPDATE telephony_stream_reservations
                        SET state = 'RELEASED', released_at = %s
                        WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                          AND owner_id = %s AND fencing_generation = %s AND state = 'ACTIVE'
                        RETURNING reservation_id;
                        """,
                        (now, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation)),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE telephony_stream_reservations
                        SET state = 'RELEASED', released_at = %s
                        WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                          AND owner_id = %s AND state = 'ACTIVE'
                        RETURNING reservation_id;
                        """,
                        (now, tenant_id, clean_carrier, call_sid, owner_id),
                    )
                return cur.fetchone() is not None
        except Exception as exc:
            logger.error("Stream reservation release failed: %s", redact_exception_message(exc))
            return False

    def get_stream_reservation(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
    ) -> Optional[StreamReservation]:
        clean_carrier = carrier.strip().lower()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT tenant_id, carrier, call_sid, reservation_id, owner_id, fencing_generation,
                       livekit_room, participant_identity, takeover_state,
                       prev_owner_id, prev_fencing_generation, prev_participant_identity, prev_livekit_room,
                       pending_eviction_identities, eviction_requested_at, eviction_confirmed_at,
                       eviction_attempts, eviction_last_error,
                       state, created_at, lease_expires_at, last_heartbeat_at, released_at
                FROM telephony_stream_reservations
                WHERE tenant_id = %s AND carrier = %s AND call_sid = %s;
                """,
                (tenant_id, clean_carrier, call_sid),
            )
            row = cur.fetchone()
            if not row:
                return None
            return _row_to_stream_reservation(row, tenant_id=tenant_id, clean_carrier=clean_carrier)

    def validate_stream_ownership(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        expected_generation: Optional[int] = None,
        *,
        require_eviction_confirmed: bool = True,
    ) -> Tuple[bool, Optional[int], Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    SELECT owner_id, fencing_generation, state, lease_expires_at, takeover_state
                    FROM telephony_stream_reservations
                    WHERE tenant_id = %s AND carrier = %s AND call_sid = %s;
                    """,
                    (tenant_id, clean_carrier, call_sid),
                )
                row = cur.fetchone()
                if not row:
                    return False, None, "RESERVATION_MISSING"
                gen = int(row["fencing_generation"])
                if row["state"] != "ACTIVE" or float(row["lease_expires_at"]) <= now:
                    return False, gen, "RESERVATION_INACTIVE_OR_EXPIRED"
                if row["owner_id"] != owner_id:
                    return False, gen, "OWNER_MISMATCH"
                if expected_generation is not None and gen != int(expected_generation):
                    return False, gen, "STALE_FENCING_GENERATION"
                tstate = str(row["takeover_state"] or TakeoverState.ACTIVE_NEW.value)
                if require_eviction_confirmed and tstate not in (
                    TakeoverState.EVICTION_CONFIRMED.value,
                    TakeoverState.ACTIVE_NEW.value,
                ):
                    return False, gen, f"TAKEOVER_EVICTION_PENDING:{tstate}"
                return True, gen, None
        except Exception as exc:
            logger.error("Stream ownership validation failed closed: %s", redact_exception_message(exc))
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def update_stream_participant_identity(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        participant_identity: str,
        *,
        expected_generation: int,
        livekit_room: Optional[str] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                ret_cols = (
                    "RETURNING tenant_id, carrier, call_sid, reservation_id, owner_id, fencing_generation, "
                    "livekit_room, participant_identity, takeover_state, prev_owner_id, prev_fencing_generation, "
                    "prev_participant_identity, pending_eviction_identities, eviction_requested_at, "
                    "eviction_confirmed_at, eviction_attempts, eviction_last_error, "
                    "state, created_at, lease_expires_at, last_heartbeat_at, released_at;"
                )
                if livekit_room:
                    cur.execute(
                        f"""
                        UPDATE telephony_stream_reservations
                        SET participant_identity = %s, livekit_room = %s
                        WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                          AND owner_id = %s AND fencing_generation = %s AND state = 'ACTIVE'
                        {ret_cols}
                        """,
                        (participant_identity, livekit_room, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation)),
                    )
                else:
                    cur.execute(
                        f"""
                        UPDATE telephony_stream_reservations
                        SET participant_identity = %s
                        WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                          AND owner_id = %s AND fencing_generation = %s AND state = 'ACTIVE'
                        {ret_cols}
                        """,
                        (participant_identity, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation)),
                    )
                row = cur.fetchone()
                if not row:
                    return False, None, "OWNERSHIP_OR_GENERATION_MISMATCH"
                return True, _row_to_stream_reservation(row, tenant_id=tenant_id, clean_carrier=clean_carrier), None
        except Exception as exc:
            logger.error("Participant identity update failed closed: %s", redact_exception_message(exc))
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def mark_stream_eviction_requested(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: int,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    UPDATE telephony_stream_reservations
                    SET takeover_state = 'EVICTION_REQUESTED',
                        eviction_requested_at = COALESCE(eviction_requested_at, %s),
                        eviction_attempts = eviction_attempts + 1
                    WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                      AND owner_id = %s AND fencing_generation = %s
                      AND state = 'ACTIVE' AND lease_expires_at > %s
                      AND takeover_state IN ('TAKEOVER_PENDING', 'EVICTION_REQUESTED')
                    RETURNING tenant_id, carrier, call_sid, reservation_id, owner_id, fencing_generation,
                              livekit_room, participant_identity, takeover_state,
                              prev_owner_id, prev_fencing_generation, prev_participant_identity,
                              pending_eviction_identities, eviction_requested_at, eviction_confirmed_at,
                              eviction_attempts, eviction_last_error,
                              state, created_at, lease_expires_at, last_heartbeat_at, released_at;
                    """,
                    (now, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation), now),
                )
                row = cur.fetchone()
                if not row:
                    return False, None, "EVICTION_REQUEST_NOT_ELIGIBLE"
                return True, _row_to_stream_reservation(row, tenant_id=tenant_id, clean_carrier=clean_carrier), None
        except Exception as exc:
            logger.error("Mark eviction requested failed closed: %s", redact_exception_message(exc))
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def record_stream_eviction_failure(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        expected_generation: int,
        error_detail: str,
    ) -> Tuple[bool, Optional[str]]:
        clean_carrier = carrier.strip().lower()
        safe_err = redact_exception_message(Exception(str(error_detail or "EVICTION_FAILED")))[:180]
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    UPDATE telephony_stream_reservations
                    SET eviction_last_error = %s
                    WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                      AND owner_id = %s AND fencing_generation = %s
                    RETURNING reservation_id;
                    """,
                    (safe_err, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation)),
                )
                ok = cur.fetchone() is not None
                return ok, (None if ok else "OWNERSHIP_OR_GENERATION_MISMATCH")
        except Exception as exc:
            logger.error("Record eviction failure failed closed: %s", redact_exception_message(exc))
            return False, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def confirm_stream_eviction(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: int,
        activate: bool = True,
        target_state_override: Optional[str] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        target_state = (
            target_state_override
            if target_state_override
            else (TakeoverState.ACTIVE_NEW.value if activate else TakeoverState.EVICTION_CONFIRMED.value)
        )
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    UPDATE telephony_stream_reservations
                    SET takeover_state = %s,
                        pending_eviction_identities = '[]',
                        eviction_confirmed_at = COALESCE(eviction_confirmed_at, %s),
                        eviction_last_error = NULL
                    WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                      AND owner_id = %s AND fencing_generation = %s
                      AND state = 'ACTIVE' AND lease_expires_at > %s
                      AND takeover_state IN ('TAKEOVER_PENDING', 'EVICTION_REQUESTED', 'EVICTION_CONFIRMED', 'SFU_OLD_GENERATION_FENCED')
                    RETURNING tenant_id, carrier, call_sid, reservation_id, owner_id, fencing_generation,
                              livekit_room, participant_identity, takeover_state,
                              prev_owner_id, prev_fencing_generation, prev_participant_identity, prev_livekit_room,
                              pending_eviction_identities, eviction_requested_at, eviction_confirmed_at,
                              eviction_attempts, eviction_last_error,
                              state, created_at, lease_expires_at, last_heartbeat_at, released_at;
                    """,
                    (target_state, now, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation), now),
                )
                row = cur.fetchone()
                if not row:
                    return False, None, "EVICTION_CONFIRM_NOT_ELIGIBLE"
                return True, _row_to_stream_reservation(row, tenant_id=tenant_id, clean_carrier=clean_carrier), None
        except Exception as exc:
            logger.error("Confirm eviction failed closed: %s", redact_exception_message(exc))
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def advance_stream_takeover_state(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        owner_id: str,
        *,
        expected_generation: int,
        target_state: str,
        allowed_from_states: Optional[Tuple[str, ...]] = None,
    ) -> Tuple[bool, Optional[StreamReservation], Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        allowed = list(allowed_from_states or (
            TakeoverState.TAKEOVER_PENDING.value,
            TakeoverState.EVICTION_REQUESTED.value,
            TakeoverState.EVICTION_CONFIRMED.value,
            TakeoverState.SFU_OLD_GENERATION_FENCED.value,
            TakeoverState.CARRIER_OLD_SESSION_CLOSED.value,
            TakeoverState.EDGE_NEW_SESSION_RESERVED.value,
            TakeoverState.WORKER_NEW_GENERATION_AUTHORIZED.value,
            TakeoverState.ACTIVE_NEW.value,
        ))
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    UPDATE telephony_stream_reservations
                    SET takeover_state = %s
                    WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                      AND owner_id = %s AND fencing_generation = %s
                      AND state = 'ACTIVE' AND lease_expires_at > %s
                      AND takeover_state = ANY(%s)
                    RETURNING tenant_id, carrier, call_sid, reservation_id, owner_id, fencing_generation,
                              livekit_room, participant_identity, takeover_state,
                              prev_owner_id, prev_fencing_generation, prev_participant_identity, prev_livekit_room,
                              pending_eviction_identities, eviction_requested_at, eviction_confirmed_at,
                              eviction_attempts, eviction_last_error,
                              state, created_at, lease_expires_at, last_heartbeat_at, released_at;
                    """,
                    (target_state, tenant_id, clean_carrier, call_sid, owner_id, int(expected_generation), now, allowed),
                )
                row = cur.fetchone()
                if not row:
                    return False, None, f"TAKEOVER_TRANSITION_REJECTED:{target_state}"
                return True, _row_to_stream_reservation(row, tenant_id=tenant_id, clean_carrier=clean_carrier), None
        except Exception as exc:
            logger.error("Advance takeover state failed closed: %s", redact_exception_message(exc))
            return False, None, f"RESERVATION_BACKEND_UNAVAILABLE: {type(exc).__name__}"

    def record_edge_audit_event(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: Optional[str],
        fencing_generation: Optional[int],
        event_type: str,
        detail: str,
    ) -> None:
        now = time.time()
        safe_detail = redact_exception_message(Exception(str(detail or "")))[:240]
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    INSERT INTO carrier_edge_audit_events
                    (tenant_id, carrier, call_sid, edge_session_id, fencing_generation, event_type, detail, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                    """,
                    (tenant_id, carrier.strip().lower(), call_sid, edge_session_id, fencing_generation, event_type[:64], safe_detail, now),
                )
        except Exception:
            pass

    def get_edge_audit_events(self, tenant_id: str, carrier: str, call_sid: str) -> List[Dict[str, Any]]:
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT event_type, edge_session_id, fencing_generation, detail, created_at
                FROM carrier_edge_audit_events
                WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                ORDER BY audit_id ASC;
                """,
                (tenant_id, carrier.strip().lower(), call_sid),
            )
            return [dict(r) for r in cur.fetchall()]

    def acquire_edge_session(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: str,
        edge_node_id: str,
        owner_worker_id: str,
        fencing_generation: int,
        ttl_sec: float = 60.0,
    ) -> Tuple[bool, Optional[EdgeSessionRecord], Optional[str]]:
        now = time.time()
        exp = now + ttl_sec
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    SELECT * FROM carrier_edge_sessions
                    WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                    FOR UPDATE;
                    """,
                    (tenant_id, clean_carrier, call_sid),
                )
                existing = cur.fetchone()
                if existing:
                    ex_gen = int(existing["fencing_generation"])
                    if ex_gen > int(fencing_generation):
                        return False, None, "STALE_EDGE_GENERATION"
                    if ex_gen == int(fencing_generation) and existing["state"] == "ACTIVE":
                        if existing["edge_session_id"] == edge_session_id:
                            return True, _row_to_edge_session(existing, tenant_id=tenant_id, clean_carrier=clean_carrier), None
                        return False, None, "EDGE_SESSION_ALREADY_EXISTS_FOR_GENERATION"
                    if existing["state"] == "ACTIVE" and bool(existing["socket_open"]):
                        return False, None, "CARRIER_OLD_SOCKET_NOT_CONFIRMED_CLOSED"
                prev_sid = existing["edge_session_id"] if existing else None
                prev_node = existing["edge_node_id"] if existing else None
                prev_gen = int(existing["fencing_generation"]) if existing else None
                cur.execute(
                    """
                    INSERT INTO carrier_edge_sessions (
                        tenant_id, carrier, call_sid, edge_session_id, edge_node_id, owner_worker_id,
                        fencing_generation, state, takeover_state, socket_open, socket_closed_at,
                        created_at, lease_expires_at, updated_at, revoked_at, revoked_reason,
                        prev_edge_session_id, prev_edge_node_id, prev_fencing_generation, pending_revocations
                    )
                    VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s, 'ACTIVE', 'EDGE_NEW_SESSION_RESERVED', TRUE, NULL,
                        %s, %s, %s, NULL, NULL,
                        %s, %s, %s, '[]'
                    )
                    ON CONFLICT (tenant_id, carrier, call_sid) DO UPDATE SET
                        edge_session_id = EXCLUDED.edge_session_id,
                        edge_node_id = EXCLUDED.edge_node_id,
                        owner_worker_id = EXCLUDED.owner_worker_id,
                        fencing_generation = EXCLUDED.fencing_generation,
                        state = 'ACTIVE',
                        takeover_state = 'EDGE_NEW_SESSION_RESERVED',
                        socket_open = TRUE,
                        socket_closed_at = NULL,
                        lease_expires_at = EXCLUDED.lease_expires_at,
                        updated_at = EXCLUDED.updated_at,
                        revoked_at = NULL,
                        revoked_reason = NULL,
                        prev_edge_session_id = EXCLUDED.prev_edge_session_id,
                        prev_edge_node_id = EXCLUDED.prev_edge_node_id,
                        prev_fencing_generation = EXCLUDED.prev_fencing_generation
                    RETURNING *;
                    """,
                    (
                        tenant_id, clean_carrier, call_sid, edge_session_id, edge_node_id, owner_worker_id,
                        int(fencing_generation), now, exp, now, prev_sid, prev_node, prev_gen,
                    ),
                )
                row = cur.fetchone()
                return True, _row_to_edge_session(row, tenant_id=tenant_id, clean_carrier=clean_carrier), None
        except Exception as exc:
            logger.error("Acquire edge session failed closed: %s", redact_exception_message(exc))
            return False, None, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def renew_edge_session(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: str,
        owner_worker_id: str,
        fencing_generation: int,
        ttl_sec: float = 60.0,
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    UPDATE carrier_edge_sessions
                    SET lease_expires_at = %s, updated_at = %s
                    WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                      AND edge_session_id = %s AND owner_worker_id = %s AND fencing_generation = %s
                      AND state = 'ACTIVE' AND socket_open = TRUE AND lease_expires_at > %s
                    RETURNING edge_session_id;
                    """,
                    (now + ttl_sec, now, tenant_id, clean_carrier, call_sid, edge_session_id, owner_worker_id, int(fencing_generation), now),
                )
                return (True, None) if cur.fetchone() is not None else (False, "EDGE_SESSION_SUPERSEDED_OR_CLOSED")
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def mark_edge_socket_closed(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: str,
        reason: str = "REVOKED",
        closed_at: Optional[float] = None,
    ) -> Tuple[bool, Optional[str]]:
        now = closed_at or time.time()
        clean_carrier = carrier.strip().lower()
        safe_reason = redact_exception_message(Exception(str(reason or "REVOKED")))[:120]
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    UPDATE carrier_edge_sessions
                    SET state = 'CLOSED',
                        socket_open = FALSE,
                        socket_closed_at = COALESCE(socket_closed_at, %s),
                        revoked_at = COALESCE(revoked_at, %s),
                        revoked_reason = COALESCE(revoked_reason, %s),
                        updated_at = %s
                    WHERE tenant_id = %s AND carrier = %s AND call_sid = %s AND edge_session_id = %s
                    RETURNING edge_session_id;
                    """,
                    (now, now, safe_reason, now, tenant_id, clean_carrier, call_sid, edge_session_id),
                )
                return (True, None) if cur.fetchone() is not None else (False, "EDGE_SESSION_MISMATCH")
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def get_edge_session(self, tenant_id: str, carrier: str, call_sid: str) -> Optional[EdgeSessionRecord]:
        clean_carrier = carrier.strip().lower()
        with self.tenant_context(tenant_id) as cur:
            cur.execute(
                """
                SELECT * FROM carrier_edge_sessions
                WHERE tenant_id = %s AND carrier = %s AND call_sid = %s;
                """,
                (tenant_id, clean_carrier, call_sid),
            )
            row = cur.fetchone()
            return _row_to_edge_session(row, tenant_id=tenant_id, clean_carrier=clean_carrier) if row else None

    def validate_edge_session(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        edge_session_id: str,
        worker_id: str,
        expected_generation: int,
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    SELECT * FROM carrier_edge_sessions
                    WHERE tenant_id = %s AND carrier = %s AND call_sid = %s;
                    """,
                    (tenant_id, clean_carrier, call_sid),
                )
                row = cur.fetchone()
                if not row:
                    return False, "EDGE_SESSION_MISSING"
                if row["state"] != "ACTIVE" or not bool(row["socket_open"]):
                    return False, f"EDGE_SESSION_NOT_ACTIVE:{row['state']}"
                if float(row["lease_expires_at"]) <= now:
                    return False, "EDGE_SESSION_EXPIRED"
                if row["edge_session_id"] != edge_session_id:
                    return False, "EDGE_SESSION_ID_MISMATCH"
                if row["owner_worker_id"] != worker_id:
                    return False, "EDGE_WORKER_MISMATCH"
                if int(row["fencing_generation"]) != int(expected_generation):
                    return False, "STALE_EDGE_GENERATION"
                return True, None
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def record_edge_authorization(
        self,
        tenant_id: str,
        nonce: str,
        *,
        edge_session_id: str,
        carrier: str,
        call_sid: str,
        fencing_generation: int,
        worker_id: str,
        expires_at: float,
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    INSERT INTO carrier_edge_authorizations
                    (tenant_id, nonce, edge_session_id, carrier, call_sid, fencing_generation, worker_id, issued_at, expires_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
                    """,
                    (tenant_id, nonce, edge_session_id, clean_carrier, call_sid, int(fencing_generation), worker_id, now, float(expires_at)),
                )
            self.record_edge_audit_event(
                tenant_id, clean_carrier, call_sid, edge_session_id=edge_session_id, fencing_generation=fencing_generation,
                event_type="EDGE_AUTH_ISSUED", detail=f"worker={worker_id}",
            )
            return True, None
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def consume_edge_authorization(
        self,
        tenant_id: str,
        nonce: str,
        *,
        edge_session_id: str,
        carrier: str,
        call_sid: str,
        fencing_generation: int,
        worker_id: str,
    ) -> Tuple[bool, Optional[str]]:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    UPDATE carrier_edge_authorizations
                    SET consumed_at = %s
                    WHERE tenant_id = %s AND nonce = %s AND edge_session_id = %s AND carrier = %s
                      AND call_sid = %s AND fencing_generation = %s AND worker_id = %s
                      AND consumed_at IS NULL AND revoked_at IS NULL AND expires_at > %s
                    RETURNING nonce;
                    """,
                    (now, tenant_id, nonce, edge_session_id, clean_carrier, call_sid, int(fencing_generation), worker_id, now),
                )
                ok = cur.fetchone() is not None
            self.record_edge_audit_event(
                tenant_id, clean_carrier, call_sid, edge_session_id=edge_session_id, fencing_generation=fencing_generation,
                event_type="EDGE_AUTH_CONSUMED" if ok else "EDGE_AUTH_REJECTED",
                detail="consumed" if ok else "replay_or_expired_or_revoked",
            )
            return (True, None) if ok else (False, "EDGE_AUTH_INVALID_OR_REPLAYED")
        except Exception as exc:
            return False, f"EDGE_BACKEND_UNAVAILABLE:{type(exc).__name__}"

    def revoke_edge_authorizations(
        self,
        tenant_id: str,
        carrier: str,
        call_sid: str,
        *,
        below_generation: Optional[int] = None,
    ) -> int:
        now = time.time()
        clean_carrier = carrier.strip().lower()
        try:
            with self.tenant_context(tenant_id) as cur:
                if below_generation is not None:
                    cur.execute(
                        """
                        UPDATE carrier_edge_authorizations
                        SET revoked_at = COALESCE(revoked_at, %s)
                        WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                          AND fencing_generation < %s AND revoked_at IS NULL;
                        """,
                        (now, tenant_id, clean_carrier, call_sid, int(below_generation)),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE carrier_edge_authorizations
                        SET revoked_at = COALESCE(revoked_at, %s)
                        WHERE tenant_id = %s AND carrier = %s AND call_sid = %s
                          AND revoked_at IS NULL;
                        """,
                        (now, tenant_id, clean_carrier, call_sid),
                    )
                return int(cur.rowcount or 0)
        except Exception:
            return 0

    def recover_expired_stream_reservations(
        self, current_time: Optional[float] = None, tenant_id: Optional[str] = None
    ) -> int:
        """Recovers expired stream reservations cleanly with maintenance audit trail."""
        now = current_time or time.time()
        recovered = 0
        if tenant_id:
            with self.tenant_context(tenant_id) as cur:
                cur.execute(
                    """
                    UPDATE telephony_stream_reservations
                    SET state = 'EXPIRED', released_at = %s
                    WHERE tenant_id = %s AND state = 'ACTIVE' AND lease_expires_at <= %s;
                    """,
                    (now, tenant_id, now),
                )
                recovered = cur.rowcount
                cur.execute(
                    """
                    INSERT INTO nexus_maintenance_audit_log
                    (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        "telephony_stream_recovery",
                        "tenant_expired_stream_reservation_recovery",
                        tenant_id,
                        recovered,
                        "SUCCESS",
                        json.dumps({"recovered_count": recovered, "threshold": now}),
                        now,
                    ),
                )
        else:
            with self.privileged_service_context("stream_reservation_recovery") as cur:
                cur.execute("SELECT set_config('nexus.maintenance_operation', 'stream_reservation_recovery', true);")
                cur.execute(
                    """
                    UPDATE telephony_stream_reservations
                    SET state = 'EXPIRED', released_at = %s
                    WHERE state = 'ACTIVE' AND lease_expires_at <= %s;
                    """,
                    (now, now),
                )
                recovered = cur.rowcount
                cur.execute(
                    """
                    INSERT INTO nexus_maintenance_audit_log
                    (service_name, operation, target_tenant_id, records_affected, status, details, executed_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        "telephony_stream_recovery",
                        "cross_tenant_expired_stream_reservation_recovery",
                        None,
                        recovered,
                        "SUCCESS",
                        json.dumps({"recovered_count": recovered, "threshold": now}),
                        now,
                    ),
                )
        return recovered
