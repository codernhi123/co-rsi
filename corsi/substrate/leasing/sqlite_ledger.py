# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Single-file SQLite WAL ledger, fencing tokens, resource leases, DLQ, and decision log."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS execution_ledger (
    execution_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    state TEXT NOT NULL,
    running_substate TEXT,
    teardown_substate TEXT,
    wait_reason TEXT,
    owner_id TEXT,
    lease_generation INTEGER NOT NULL DEFAULT 0,
    lease_expires_at REAL,
    driver_type TEXT,
    remote_ref TEXT,
    queued_at REAL,
    acquiring_at REAL,
    running_at REAL,
    teardown_at REAL,
    finished_at REAL,
    working_elapsed_sec REAL NOT NULL DEFAULT 0.0,
    result_digest TEXT,
    result_json TEXT,
    error_reason TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_execution_ledger_run_state
    ON execution_ledger (run_id, state);

CREATE TABLE IF NOT EXISTS resource_leases (
    domain TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    state TEXT NOT NULL,
    execution_id TEXT,
    owner_id TEXT,
    affinity_group TEXT,
    lease_generation INTEGER NOT NULL DEFAULT 0,
    lease_expires_at REAL,
    expected_pids_json TEXT NOT NULL DEFAULT '[]',
    claim_pool TEXT,
    host_id TEXT NOT NULL DEFAULT 'local',
    device_type TEXT NOT NULL DEFAULT '',
    quarantine_reason TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (domain, resource_id)
);

CREATE TABLE IF NOT EXISTS affinity_bindings (
    domain TEXT NOT NULL,
    affinity_group TEXT NOT NULL,
    resource_ids_json TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (domain, affinity_group)
);

CREATE TABLE IF NOT EXISTS dead_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    failure_kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    retryable INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 1,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dead_letters_run
    ON dead_letters (run_id, id);

CREATE TABLE IF NOT EXISTS decision_records (
    stream_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    consumed_json TEXT NOT NULL,
    cancelled_json TEXT NOT NULL,
    successors_json TEXT NOT NULL,
    state_json TEXT NOT NULL,
    champion_generation INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    PRIMARY KEY (stream_id, seq)
);

CREATE TABLE IF NOT EXISTS execution_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    execution_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    event_kind TEXT NOT NULL,
    stage TEXT,
    wait_reason TEXT,
    actor TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_execution_events_exec
    ON execution_events (execution_id, id);
"""

_TERMINAL_STATES = frozenset({"Completed", "Failed", "TimedOut", "Cancelled", "Quarantined"})


class StaleFenceError(RuntimeError):
    """Raised when a fenced write observes rowcount == 0 due to stale owner or lease_generation."""


class LedgerError(RuntimeError):
    """Raised on ledger invariants or unrecoverable storage failure."""


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _json_dumps(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _row_to_execution(row: sqlite3.Row) -> dict[str, object]:
    data = dict(row)
    data["metadata"] = json.loads(data.pop("metadata_json") or "{}")
    raw_result = data.pop("result_json")
    data["result"] = None if raw_result is None else json.loads(raw_result)
    return data


class SqliteLedger:
    """Thread- and multi-process-safe single-file SQLite WAL ledger with BEGIN IMMEDIATE fencing."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        busy_timeout_ms: int = 5000,
        init_retries: int = 12,
        tx_retries: int = 16,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout_ms = busy_timeout_ms
        self.init_retries = init_retries
        self.tx_retries = tx_retries
        self._thread_lock = threading.RLock()
        self._closed = False
        self._conn = self._open_connection()
        self._initialize_schema()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        for attempt in range(self.init_retries):
            try:
                conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
                return conn
            except sqlite3.OperationalError as exc:
                if not _is_busy_error(exc) or attempt == self.init_retries - 1:
                    conn.close()
                    raise
                time.sleep(min(0.05, 0.005 * (attempt + 1)))
        return conn

    def _initialize_schema(self) -> None:
        with self._thread_lock:
            last_error: sqlite3.OperationalError | None = None
            for attempt in range(self.tx_retries):
                try:
                    self._conn.executescript(_SCHEMA_SQL)
                    return
                except sqlite3.OperationalError as exc:
                    if not _is_busy_error(exc):
                        raise
                    last_error = exc
                    time.sleep(min(0.05, 0.002 * (attempt + 1)))
            raise LedgerError("Timed out initializing SQLite schema") from last_error

    def close(self) -> None:
        with self._thread_lock:
            if self._closed:
                return
            self._closed = True
            try:
                if not self._conn.in_transaction:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()

    @contextmanager
    def immediate_tx(self) -> Iterator[sqlite3.Connection]:
        """Execute an atomic BEGIN IMMEDIATE transaction with bounded SQLITE_BUSY retry."""
        with self._thread_lock:
            last_error: sqlite3.OperationalError | None = None
            for attempt in range(self.tx_retries):
                try:
                    self._conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    if not _is_busy_error(exc):
                        raise
                    last_error = exc
                    time.sleep(min(0.05, 0.002 * (attempt + 1)))
            else:
                raise LedgerError("Timed out acquiring BEGIN IMMEDIATE transaction") from last_error
            try:
                yield self._conn
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                if self._conn.in_transaction:
                    self._conn.execute("COMMIT")

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield the SQLite connection under the ledger lock for read-only queries."""
        with self._thread_lock:
            yield self._conn

    @staticmethod
    def insert_event(
        conn: sqlite3.Connection,
        execution_id: str,
        run_id: str,
        event_kind: str,
        *,
        stage: str | None = None,
        wait_reason: str | None = None,
        actor: str | None = None,
        detail: Mapping[str, object] | None = None,
        now: float | None = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        conn.execute(
            """
            INSERT INTO execution_events
                (execution_id, run_id, event_kind, stage, wait_reason, actor, detail_json, at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (execution_id, run_id, event_kind, stage, wait_reason, actor, _json_dumps(dict(detail or {})), ts),
        )

    def record_event(
        self,
        execution_id: str,
        run_id: str,
        event_kind: str,
        *,
        stage: str | None = None,
        wait_reason: str | None = None,
        actor: str | None = None,
        detail: Mapping[str, object] | None = None,
        now: float | None = None,
    ) -> None:
        with self.immediate_tx() as conn:
            self.insert_event(
                conn,
                execution_id,
                run_id,
                event_kind,
                stage=stage,
                wait_reason=wait_reason,
                actor=actor,
                detail=detail,
                now=now,
            )

    def enqueue_execution(
        self,
        execution_id: str,
        run_id: str,
        *,
        wait_reason: str | None = None,
        metadata: Mapping[str, object] | None = None,
        now: float | None = None,
    ) -> dict[str, object]:
        ts = time.time() if now is None else float(now)
        encoded_meta = _json_dumps(dict(metadata or {}))
        with self.immediate_tx() as conn:
            existing = conn.execute(
                "SELECT * FROM execution_ledger WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if existing is not None:
                if existing["run_id"] != run_id:
                    raise LedgerError(f"Execution {execution_id} already exists for another run")
                return _row_to_execution(existing)
            conn.execute(
                """
                INSERT INTO execution_ledger (
                    execution_id, run_id, state, wait_reason, queued_at, metadata_json, updated_at
                ) VALUES (?, ?, 'Queued', ?, ?, ?, ?)
                """,
                (execution_id, run_id, wait_reason, ts, encoded_meta, ts),
            )
            self.insert_event(
                conn,
                execution_id,
                run_id,
                "enqueued",
                stage="Queued",
                wait_reason=wait_reason,
                now=ts,
            )
            row = conn.execute(
                "SELECT * FROM execution_ledger WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise LedgerError(f"Execution {execution_id} missing after enqueue")
            return _row_to_execution(row)

    def claim_execution(
        self,
        execution_id: str,
        owner_id: str,
        *,
        ttl_sec: float,
        now: float | None = None,
    ) -> int:
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive")
        ts = time.time() if now is None else float(now)
        expires_at = ts + ttl_sec
        with self.immediate_tx() as conn:
            cursor = conn.execute(
                """
                UPDATE execution_ledger
                   SET state = 'Acquiring',
                       owner_id = ?,
                       lease_generation = lease_generation + 1,
                       lease_expires_at = ?,
                       acquiring_at = COALESCE(acquiring_at, ?),
                       wait_reason = NULL,
                       updated_at = ?
                 WHERE execution_id = ?
                   AND (
                       state IN ('Queued', 'LeaseExpired')
                       OR (state IN ('Acquiring', 'Running') AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)
                   )
                """,
                (owner_id, expires_at, ts, ts, execution_id, ts),
            )
            if cursor.rowcount == 0:
                raise StaleFenceError(f"Cannot claim execution {execution_id}: already claimed or terminal")
            row = conn.execute(
                "SELECT run_id, lease_generation FROM execution_ledger WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise LedgerError(f"Execution {execution_id} missing after claim")
            generation = int(row["lease_generation"])
            self.insert_event(
                conn,
                execution_id,
                row["run_id"],
                "claimed",
                stage="Acquiring",
                actor=owner_id,
                detail={"lease_generation": generation, "ttl_sec": ttl_sec},
                now=ts,
            )
            return generation

    def expire_stale_executions(self, *, now: float | None = None) -> list[str]:
        ts = time.time() if now is None else float(now)
        with self.immediate_tx() as conn:
            rows = conn.execute(
                """
                SELECT execution_id, run_id, lease_generation
                  FROM execution_ledger
                 WHERE state IN ('Acquiring', 'Running')
                   AND lease_expires_at IS NOT NULL
                   AND lease_expires_at <= ?
                """,
                (ts,),
            ).fetchall()
            expired_ids = [row["execution_id"] for row in rows]
            if rows:
                conn.execute(
                    """
                    UPDATE execution_ledger
                       SET state = 'LeaseExpired',
                           updated_at = ?
                     WHERE state IN ('Acquiring', 'Running')
                       AND lease_expires_at IS NOT NULL
                       AND lease_expires_at <= ?
                    """,
                    (ts, ts),
                )
                for row in rows:
                    self.insert_event(
                        conn,
                        row["execution_id"],
                        row["run_id"],
                        "lease_expired",
                        stage="LeaseExpired",
                        detail={"lease_generation": row["lease_generation"]},
                        now=ts,
                    )
            return expired_ids

    def heartbeat_execution(
        self,
        execution_id: str,
        owner_id: str,
        lease_generation: int,
        *,
        ttl_sec: float,
        working_elapsed_sec: float | None = None,
        running_substate: str | None = None,
        wait_reason: str | None = None,
        now: float | None = None,
    ) -> None:
        if ttl_sec <= 0:
            raise ValueError("ttl_sec must be positive")
        ts = time.time() if now is None else float(now)
        with self.immediate_tx() as conn:
            cursor = conn.execute(
                """
                UPDATE execution_ledger
                   SET lease_expires_at = ?,
                       working_elapsed_sec = COALESCE(?, working_elapsed_sec),
                       running_substate = COALESCE(?, running_substate),
                       wait_reason = ?,
                       updated_at = ?
                 WHERE execution_id = ?
                   AND owner_id = ?
                   AND lease_generation = ?
                   AND state IN ('Acquiring', 'Running', 'Teardown')
                """,
                (
                    ts + ttl_sec,
                    working_elapsed_sec,
                    running_substate,
                    wait_reason,
                    ts,
                    execution_id,
                    owner_id,
                    lease_generation,
                ),
            )
            if cursor.rowcount == 0:
                raise StaleFenceError(
                    f"Stale heartbeat for {execution_id} owner={owner_id} gen={lease_generation}"
                )

    def transition_execution(
        self,
        execution_id: str,
        owner_id: str,
        lease_generation: int,
        *,
        state: str,
        running_substate: str | None = None,
        teardown_substate: str | None = None,
        wait_reason: str | None = None,
        driver_type: str | None = None,
        remote_ref: str | None = None,
        working_elapsed_sec: float | None = None,
        actor: str | None = None,
        now: float | None = None,
    ) -> None:
        if state in _TERMINAL_STATES:
            raise ValueError("Use commit_execution for terminal states")
        ts = time.time() if now is None else float(now)
        acquiring_at = ts if state == "Acquiring" else None
        running_at = ts if state == "Running" else None
        teardown_at = ts if state == "Teardown" else None
        with self.immediate_tx() as conn:
            prev = conn.execute(
                """
                SELECT run_id, state, running_substate, teardown_substate, wait_reason
                  FROM execution_ledger
                 WHERE execution_id = ?
                   AND owner_id = ?
                   AND lease_generation = ?
                   AND state NOT IN ('Completed', 'Failed', 'TimedOut', 'Cancelled', 'Quarantined')
                """,
                (execution_id, owner_id, lease_generation),
            ).fetchone()
            if prev is None:
                raise StaleFenceError(
                    f"Stale transition for {execution_id} owner={owner_id} gen={lease_generation}"
                )
            cursor = conn.execute(
                """
                UPDATE execution_ledger
                   SET state = ?,
                       running_substate = ?,
                       teardown_substate = ?,
                       wait_reason = ?,
                       driver_type = COALESCE(?, driver_type),
                       remote_ref = COALESCE(?, remote_ref),
                       acquiring_at = COALESCE(acquiring_at, ?),
                       running_at = COALESCE(running_at, ?),
                       teardown_at = COALESCE(teardown_at, ?),
                       working_elapsed_sec = COALESCE(?, working_elapsed_sec),
                       updated_at = ?
                 WHERE execution_id = ?
                   AND owner_id = ?
                   AND lease_generation = ?
                   AND state NOT IN ('Completed', 'Failed', 'TimedOut', 'Cancelled', 'Quarantined')
                """,
                (
                    state,
                    running_substate,
                    teardown_substate,
                    wait_reason,
                    driver_type,
                    remote_ref,
                    acquiring_at,
                    running_at,
                    teardown_at,
                    working_elapsed_sec,
                    ts,
                    execution_id,
                    owner_id,
                    lease_generation,
                ),
            )
            if cursor.rowcount == 0:
                raise StaleFenceError(
                    f"Stale transition for {execution_id} owner={owner_id} gen={lease_generation}"
                )
            if (
                prev["state"],
                prev["running_substate"],
                prev["teardown_substate"],
                prev["wait_reason"],
            ) != (state, running_substate, teardown_substate, wait_reason):
                self.insert_event(
                    conn,
                    execution_id,
                    prev["run_id"],
                    "stage_transition",
                    stage=state,
                    wait_reason=wait_reason,
                    actor=actor or owner_id,
                    detail={
                        "lease_generation": lease_generation,
                        "running_substate": running_substate,
                        "teardown_substate": teardown_substate,
                    },
                    now=ts,
                )

    def commit_execution(
        self,
        execution_id: str,
        owner_id: str,
        lease_generation: int,
        *,
        terminal_state: str,
        working_elapsed_sec: float,
        result_digest: str | None = None,
        result_payload: Mapping[str, object] | None = None,
        error_reason: str | None = None,
        actor: str | None = None,
        now: float | None = None,
    ) -> None:
        if terminal_state not in _TERMINAL_STATES:
            raise ValueError(f"Invalid terminal_state: {terminal_state!r}")
        ts = time.time() if now is None else float(now)
        encoded_result = None if result_payload is None else _json_dumps(dict(result_payload))
        with self.immediate_tx() as conn:
            cursor = conn.execute(
                """
                UPDATE execution_ledger
                   SET state = ?,
                       running_substate = NULL,
                       teardown_substate = NULL,
                       wait_reason = NULL,
                       working_elapsed_sec = ?,
                       result_digest = ?,
                       result_json = ?,
                       error_reason = ?,
                       finished_at = ?,
                       updated_at = ?
                 WHERE execution_id = ?
                   AND owner_id = ?
                   AND lease_generation = ?
                   AND state NOT IN ('Completed', 'Failed', 'TimedOut', 'Cancelled', 'Quarantined')
                """,
                (
                    terminal_state,
                    float(working_elapsed_sec),
                    result_digest,
                    encoded_result,
                    error_reason,
                    ts,
                    ts,
                    execution_id,
                    owner_id,
                    lease_generation,
                ),
            )
            if cursor.rowcount == 0:
                raise StaleFenceError(
                    f"Stale commit for {execution_id} owner={owner_id} gen={lease_generation}"
                )
            row = conn.execute(
                "SELECT run_id FROM execution_ledger WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise LedgerError(f"Execution {execution_id} missing after commit")
            self.insert_event(
                conn,
                execution_id,
                row["run_id"],
                "committed",
                stage=terminal_state,
                actor=actor or owner_id,
                detail={
                    "lease_generation": lease_generation,
                    "result_digest": result_digest,
                    "error_reason": error_reason,
                },
                now=ts,
            )

    def commit_unclaimed_terminal(
        self,
        execution_id: str,
        *,
        terminal_state: str,
        wait_reason: str | None = None,
        error_reason: str | None = None,
        actor: str | None = None,
        now: float | None = None,
    ) -> None:
        """Finalize a Queued execution that never acquired a lease (e.g., infeasible or cancelled)."""
        if terminal_state not in _TERMINAL_STATES:
            raise ValueError(f"Invalid terminal_state: {terminal_state!r}")
        ts = time.time() if now is None else float(now)
        with self.immediate_tx() as conn:
            cursor = conn.execute(
                """
                UPDATE execution_ledger
                   SET state = ?,
                       wait_reason = ?,
                       error_reason = ?,
                       finished_at = ?,
                       updated_at = ?
                 WHERE execution_id = ?
                   AND state IN ('Queued', 'LeaseExpired')
                """,
                (terminal_state, wait_reason, error_reason, ts, ts, execution_id),
            )
            if cursor.rowcount == 0:
                raise StaleFenceError(f"Execution {execution_id} is not in Queued/LeaseExpired state")
            row = conn.execute(
                "SELECT run_id FROM execution_ledger WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise LedgerError(f"Execution {execution_id} missing after unclaimed terminal commit")
            self.insert_event(
                conn,
                execution_id,
                row["run_id"],
                "committed",
                stage=terminal_state,
                wait_reason=wait_reason,
                actor=actor or "coordinator",
                detail={"error_reason": error_reason},
                now=ts,
            )

    def get_execution(self, execution_id: str) -> dict[str, object] | None:
        with self._thread_lock:
            row = self._conn.execute(
                "SELECT * FROM execution_ledger WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            return None if row is None else _row_to_execution(row)

    def list_unfinished_executions(self, run_id: str | None = None) -> list[dict[str, object]]:
        with self._thread_lock:
            if run_id is None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM execution_ledger
                     WHERE state NOT IN ('Completed', 'Failed', 'TimedOut', 'Cancelled', 'Quarantined')
                     ORDER BY queued_at, execution_id
                    """
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM execution_ledger
                     WHERE run_id = ?
                       AND state NOT IN ('Completed', 'Failed', 'TimedOut', 'Cancelled', 'Quarantined')
                     ORDER BY queued_at, execution_id
                    """,
                    (run_id,),
                ).fetchall()
            return [_row_to_execution(row) for row in rows]

    def record_dead_letter(
        self,
        execution_id: str,
        run_id: str,
        *,
        failure_kind: str,
        reason: str,
        retryable: bool = False,
        attempts: int = 1,
        payload: Mapping[str, object] | None = None,
        now: float | None = None,
    ) -> int:
        ts = time.time() if now is None else float(now)
        with self.immediate_tx() as conn:
            cursor = conn.execute(
                """
                INSERT INTO dead_letters
                    (execution_id, run_id, failure_kind, reason, retryable, attempts, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    execution_id,
                    run_id,
                    failure_kind,
                    reason,
                    1 if retryable else 0,
                    int(attempts),
                    _json_dumps(dict(payload or {})),
                    ts,
                ),
            )
            self.insert_event(
                conn,
                execution_id,
                run_id,
                "dead_lettered",
                detail={"failure_kind": failure_kind, "reason": reason, "attempts": attempts},
                now=ts,
            )
            if cursor.lastrowid is None:
                raise LedgerError(f"Dead-letter insert for {execution_id} returned no rowid")
            return int(cursor.lastrowid)

    def list_dead_letters(self, run_id: str | None = None) -> list[dict[str, object]]:
        with self._thread_lock:
            if run_id is None:
                rows = self._conn.execute("SELECT * FROM dead_letters ORDER BY id").fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM dead_letters WHERE run_id = ? ORDER BY id",
                    (run_id,),
                ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["retryable"] = bool(item["retryable"])
                item["payload"] = json.loads(item.pop("payload_json") or "{}")
                result.append(item)
            return result

    def append_decision(
        self,
        stream_id: str,
        seq: int,
        *,
        consumed: Sequence[str],
        cancelled: Sequence[str],
        successors: Sequence[object],
        state: object,
        champion_generation: int = 0,
        now: float | None = None,
    ) -> dict[str, object]:
        if seq < 0:
            raise ValueError("Decision sequence must be nonnegative")
        ts = time.time() if now is None else float(now)
        with self.immediate_tx() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), -1) AS max_seq FROM decision_records WHERE stream_id = ?",
                (stream_id,),
            ).fetchone()
            if row is None:
                raise LedgerError(f"Failed to query decision seq for {stream_id}")
            expected_seq = int(row["max_seq"]) + 1
            if seq != expected_seq:
                raise LedgerError(f"Non-monotonic decision seq for {stream_id}: expected {expected_seq}, got {seq}")
            normalized_successors = dict(successors) if isinstance(successors, Mapping) else list(successors)
            conn.execute(
                """
                INSERT INTO decision_records (
                    stream_id, seq, consumed_json, cancelled_json,
                    successors_json, state_json, champion_generation, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    stream_id,
                    seq,
                    _json_dumps(list(consumed)),
                    _json_dumps(list(cancelled)),
                    _json_dumps(normalized_successors),
                    _json_dumps(state),
                    int(champion_generation),
                    ts,
                ),
            )
            return {
                "stream_id": stream_id,
                "seq": seq,
                "consumed": list(consumed),
                "cancelled": list(cancelled),
                "successors": normalized_successors,
                "state": state,
                "champion_generation": int(champion_generation),
                "created_at": ts,
            }

    def has_decisions(self, stream_id: str) -> bool:
        with self._thread_lock:
            row = self._conn.execute(
                "SELECT 1 FROM decision_records WHERE stream_id = ? LIMIT 1",
                (stream_id,),
            ).fetchone()
            return row is not None

    def load_decisions(self, stream_id: str) -> list[dict[str, object]]:
        with self._thread_lock:
            rows = self._conn.execute(
                "SELECT * FROM decision_records WHERE stream_id = ? ORDER BY seq ASC",
                (stream_id,),
            ).fetchall()
            return [
                {
                    "stream_id": row["stream_id"],
                    "seq": int(row["seq"]),
                    "consumed": json.loads(row["consumed_json"]),
                    "cancelled": json.loads(row["cancelled_json"]),
                    "successors": json.loads(row["successors_json"]),
                    "state": json.loads(row["state_json"]),
                    "champion_generation": int(row["champion_generation"]),
                    "created_at": float(row["created_at"]),
                }
                for row in rows
            ]

    def why(self, execution_id: str) -> dict[str, object]:
        """Return a structured diagnostic report explaining execution state, waits, leases, and events."""
        with self._thread_lock:
            exec_row = self._conn.execute(
                "SELECT * FROM execution_ledger WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
            lease_rows = self._conn.execute(
                "SELECT * FROM resource_leases WHERE execution_id = ? ORDER BY domain, resource_id",
                (execution_id,),
            ).fetchall()
            event_rows = self._conn.execute(
                "SELECT * FROM execution_events WHERE execution_id = ? ORDER BY id ASC",
                (execution_id,),
            ).fetchall()
            dead_letter_rows = self._conn.execute(
                "SELECT * FROM dead_letters WHERE execution_id = ? ORDER BY id ASC",
                (execution_id,),
            ).fetchall()
        leases = [dict(row) for row in lease_rows]
        events = []
        for row in event_rows:
            events.append(
                {
                    "id": int(row["id"]),
                    "event_kind": row["event_kind"],
                    "stage": row["stage"],
                    "wait_reason": row["wait_reason"],
                    "actor": row["actor"],
                    "detail": json.loads(row["detail_json"] or "{}"),
                    "at": float(row["at"]),
                }
            )
        dlq_rows = [dict(row) for row in dead_letter_rows]
        execution = None if exec_row is None else _row_to_execution(exec_row)
        if execution is None:
            summary = f"Execution {execution_id} not found in ledger"
        else:
            parts = [f"state={execution['state']}"]
            if execution.get("running_substate"):
                parts.append(f"substate={execution['running_substate']}")
            if execution.get("teardown_substate"):
                parts.append(f"teardown={execution['teardown_substate']}")
            if execution.get("wait_reason"):
                parts.append(f"wait_reason={execution['wait_reason']}")
            if execution.get("error_reason"):
                parts.append(f"error={execution['error_reason']}")
            if leases:
                parts.append(
                    "leases=" + ",".join(f"{item['domain']}:{item['resource_id']}({item['state']})" for item in leases)
                )
            summary = " ".join(parts)
        return {
            "execution_id": execution_id,
            "execution": execution,
            "leases": leases,
            "dead_letters": dlq_rows,
            "events": events,
            "summary": summary,
        }
