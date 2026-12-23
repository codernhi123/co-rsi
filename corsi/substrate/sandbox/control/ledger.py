# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SQLite WAL execution ledger replacing full-directory JSON sweeps."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from corsi.substrate.sandbox.backends.protocol import (
    ExecutionRecord,
    ExecutionRole,
    ExecutionState,
    IsolationLevel,
)
from corsi.substrate.sandbox.egress.metering import MeteringReceipt
from corsi.substrate.sandbox.errors import SandboxError

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sandbox_executions (
    run_id TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    role TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    deadline_at REAL NOT NULL,
    cleanup_confirmed INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL,
    backend_type TEXT NOT NULL DEFAULT '',
    isolation_level TEXT NOT NULL DEFAULT 'runc',
    handle_id TEXT,
    remote_instance_id TEXT,
    idempotency_key TEXT,
    run_scope TEXT,
    audit_saved INTEGER NOT NULL DEFAULT 0,
    metering_json TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (run_id, execution_id)
);
CREATE INDEX IF NOT EXISTS idx_sandbox_exec_reconcile
ON sandbox_executions (cleanup_confirmed, deadline_at);
"""


def _row_to_record(row: sqlite3.Row) -> ExecutionRecord:
    return ExecutionRecord(
        run_id=str(row["run_id"]),
        execution_id=str(row["execution_id"]),
        role=row["role"],
        request_digest=str(row["request_digest"]),
        deadline_at=float(row["deadline_at"]),
        cleanup_confirmed=bool(row["cleanup_confirmed"]),
        state=ExecutionState(str(row["state"])),
        backend_type=str(row["backend_type"] or ""),
        isolation_level=row["isolation_level"],
        handle_id=row["handle_id"],
        remote_instance_id=row["remote_instance_id"],
        idempotency_key=row["idempotency_key"],
        run_scope=row["run_scope"],
    )


@runtime_checkable
class LedgerStore(Protocol):
    """Plug-in control-plane protocol for durable or centralized execution ledger storage."""

    def get(self, run_id: str, execution_id: str) -> ExecutionRecord | None:
        ...

    def register_intent(self, record: ExecutionRecord) -> ExecutionRecord:
        ...

    def transition(
        self,
        run_id: str,
        execution_id: str,
        new_state: ExecutionState,
        *,
        handle_id: str | None = None,
        remote_instance_id: str | None = None,
        idempotency_key: str | None = None,
        run_scope: str | None = None,
    ) -> ExecutionRecord:
        ...

    def save_metering(self, run_id: str, execution_id: str, receipt: MeteringReceipt | dict[str, Any]) -> None:
        ...

    def list_expired(self, now: float | None = None) -> list[ExecutionRecord]:
        ...

    def close(self) -> None:
        ...


class ExecutionLedger:
    """Durable SQLite WAL ledger for sandbox lifecycle, tombstones, and independent audit saving."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get(self, run_id: str, execution_id: str) -> ExecutionRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sandbox_executions WHERE run_id = ? AND execution_id = ?",
                (run_id, execution_id),
            ).fetchone()
            return _row_to_record(row) if row is not None else None

    def get_metering(self, run_id: str, execution_id: str) -> tuple[bool, dict[str, Any] | None]:
        with self._lock:
            row = self._conn.execute(
                "SELECT audit_saved, metering_json FROM sandbox_executions WHERE run_id = ? AND execution_id = ?",
                (run_id, execution_id),
            ).fetchone()
            if row is None:
                return False, None
            raw = row["metering_json"]
            return bool(row["audit_saved"]), json.loads(raw) if raw else None

    def register_intent(self, record: ExecutionRecord) -> ExecutionRecord:
        """Persist initial execution intent idempotently; reject conflicting digests or tombstones."""
        with self._lock:
            existing = self.get(record.run_id, record.execution_id)
            if existing is not None:
                if existing.state == ExecutionState.CANCELLED_TOMBSTONE:
                    raise SandboxError("Execution was cancelled before creation (tombstone)")
                if existing.request_digest != record.request_digest:
                    raise ValueError("Conflicting sandbox execution payload for existing identity")
                return existing
            self._conn.execute(
                """
                INSERT INTO sandbox_executions (
                    run_id, execution_id, role, request_digest, deadline_at,
                    cleanup_confirmed, state, backend_type, isolation_level,
                    handle_id, remote_instance_id, idempotency_key, run_scope,
                    audit_saved, metering_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)
                """,
                (
                    record.run_id,
                    record.execution_id,
                    record.role,
                    record.request_digest,
                    float(record.deadline_at),
                    int(record.cleanup_confirmed),
                    record.state.value,
                    record.backend_type,
                    record.isolation_level,
                    record.handle_id,
                    record.remote_instance_id,
                    record.idempotency_key,
                    record.run_scope,
                    time.time(),
                ),
            )
            self._conn.commit()
            return record

    def mark_tombstone(
        self,
        run_id: str,
        execution_id: str,
        *,
        role: ExecutionRole = "candidate",
        deadline_at: float = 0.0,
        isolation_level: IsolationLevel = "runc",
    ) -> ExecutionRecord:
        """Record a cancellation tombstone if execution has not yet been created."""
        with self._lock:
            existing = self.get(run_id, execution_id)
            if existing is not None:
                if existing.state == ExecutionState.PENDING_CREATE:
                    return self.transition(run_id, execution_id, ExecutionState.CANCELLED_TOMBSTONE)
                return existing
            tombstone = ExecutionRecord(
                run_id=run_id,
                execution_id=execution_id,
                role=role,
                request_digest="cancelled-tombstone",
                deadline_at=deadline_at,
                cleanup_confirmed=True,
                state=ExecutionState.CANCELLED_TOMBSTONE,
                isolation_level=isolation_level,
            )
            self._conn.execute(
                """
                INSERT INTO sandbox_executions (
                    run_id, execution_id, role, request_digest, deadline_at,
                    cleanup_confirmed, state, backend_type, isolation_level,
                    handle_id, remote_instance_id, idempotency_key, run_scope,
                    audit_saved, metering_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, '', ?, NULL, NULL, NULL, NULL, 0, NULL, ?)
                """,
                (
                    tombstone.run_id,
                    tombstone.execution_id,
                    tombstone.role,
                    tombstone.request_digest,
                    float(tombstone.deadline_at),
                    tombstone.state.value,
                    tombstone.isolation_level,
                    time.time(),
                ),
            )
            self._conn.commit()
            return tombstone

    def transition(
        self,
        run_id: str,
        execution_id: str,
        new_state: ExecutionState,
        **updates: Any,
    ) -> ExecutionRecord:
        """Advance state machine strictly along allowed transitions and persist updated fields."""
        allowed_fields = {
            "backend_type",
            "isolation_level",
            "handle_id",
            "remote_instance_id",
            "idempotency_key",
            "run_scope",
        }
        unknown = set(updates) - allowed_fields
        if unknown:
            raise ValueError(f"Unsupported ExecutionRecord update fields: {sorted(unknown)}")
        with self._lock:
            record = self.get(run_id, execution_id)
            if record is None:
                raise KeyError(f"Execution record not found: ({run_id!r}, {execution_id!r})")
            record.transition_to(new_state)
            for key, value in updates.items():
                setattr(record, key, value)
            self._conn.execute(
                """
                UPDATE sandbox_executions
                SET state = ?, cleanup_confirmed = ?, backend_type = ?, isolation_level = ?,
                    handle_id = ?, remote_instance_id = ?, idempotency_key = ?, run_scope = ?, updated_at = ?
                WHERE run_id = ? AND execution_id = ?
                """,
                (
                    record.state.value,
                    int(record.cleanup_confirmed),
                    record.backend_type,
                    record.isolation_level,
                    record.handle_id,
                    record.remote_instance_id,
                    record.idempotency_key,
                    record.run_scope,
                    time.time(),
                    run_id,
                    execution_id,
                ),
            )
            self._conn.commit()
            return record

    def save_metering(self, run_id: str, execution_id: str, receipt: MeteringReceipt | dict[str, Any]) -> None:
        """Persist metering receipt independently of cleanup_confirmed."""
        payload = receipt.to_dict() if isinstance(receipt, MeteringReceipt) else dict(receipt)
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE sandbox_executions
                SET audit_saved = 1, metering_json = ?, updated_at = ?
                WHERE run_id = ? AND execution_id = ?
                """,
                (json.dumps(payload, sort_keys=True), time.time(), run_id, execution_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Execution record not found: ({run_id!r}, {execution_id!r})")
            self._conn.commit()

    def list_expired(self, now: float | None = None) -> list[ExecutionRecord]:
        """Return unconfirmed executions whose deadline has passed using the indexed query."""
        cutoff = time.time() if now is None else float(now)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM sandbox_executions
                WHERE cleanup_confirmed = 0 AND deadline_at <= ?
                  AND state NOT IN (?, ?, ?)
                ORDER BY deadline_at ASC
                """,
                (
                    cutoff,
                    ExecutionState.FAILED_PREFLIGHT.value,
                    ExecutionState.CANCELLED_TOMBSTONE.value,
                    ExecutionState.CLEANUP_CONFIRMED.value,
                ),
            ).fetchall()
            return [_row_to_record(row) for row in rows]

    def list_unconfirmed(self) -> list[ExecutionRecord]:
        """Return all non-terminal executions needing reconciliation."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM sandbox_executions
                WHERE cleanup_confirmed = 0
                  AND state NOT IN (?, ?, ?)
                ORDER BY updated_at ASC
                """,
                (
                    ExecutionState.FAILED_PREFLIGHT.value,
                    ExecutionState.CANCELLED_TOMBSTONE.value,
                    ExecutionState.CLEANUP_CONFIRMED.value,
                ),
            ).fetchall()
            return [_row_to_record(row) for row in rows]
