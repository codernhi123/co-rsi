# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared contracts for cross-entry run ownership leases and liveness."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, cast

RunEntrySource = Literal["cli", "lab", "mcp", "external"]
RunExecutionMode = Literal["os_light", "container", "sandbox", "remote"]
ResolvedRunStatus = Literal["running", "completed", "stopped", "failed", "unobserved"]

RUN_ENTRY_SOURCES: tuple[RunEntrySource, ...] = ("cli", "lab", "mcp", "external")
RUN_EXECUTION_MODES: tuple[RunExecutionMode, ...] = ("os_light", "container", "sandbox", "remote")
RESOLVED_RUN_STATUSES: tuple[ResolvedRunStatus, ...] = (
    "running",
    "completed",
    "stopped",
    "failed",
    "unobserved",
)


def normalize_entry_source(value: object, *, default: RunEntrySource = "cli") -> RunEntrySource:
    """Normalize an entry-source value to one of the known literals."""
    if isinstance(value, str) and value in RUN_ENTRY_SOURCES:
        return cast(RunEntrySource, value)
    return default


def normalize_execution_mode(value: object, *, default: RunExecutionMode = "os_light") -> RunExecutionMode:
    """Normalize an execution-mode value to one of the known literals."""
    if isinstance(value, str) and value in RUN_EXECUTION_MODES:
        return cast(RunExecutionMode, value)
    return default


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class RunOwnerLease:
    """Process-identity companion lease written beside run.lock."""

    pid: int
    pgid: int
    proc_start_token: str
    entry_source: RunEntrySource
    execution_mode: RunExecutionMode
    started_at: str
    schema_version: int = 1
    run_id: str | None = None
    hostname: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the lease to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "pid": self.pid,
            "pgid": self.pgid,
            "proc_start_token": self.proc_start_token,
            "entry_source": self.entry_source,
            "execution_mode": self.execution_mode,
            "started_at": self.started_at,
            "run_id": self.run_id,
            "hostname": self.hostname,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RunOwnerLease:
        """Validate and deserialize a RunOwnerLease from a dictionary."""
        if not isinstance(payload, dict):
            raise ValueError("RunOwnerLease payload must be a mapping")
        schema_version = payload.get("schema_version", 1)
        pid = payload.get("pid")
        pgid = payload.get("pgid")
        proc_start_token = payload.get("proc_start_token")
        entry_source = payload.get("entry_source")
        execution_mode = payload.get("execution_mode")
        started_at = payload.get("started_at")
        run_id = payload.get("run_id")
        hostname = payload.get("hostname")

        if not _is_strict_int(schema_version) or schema_version < 1:
            raise ValueError("RunOwnerLease schema_version must be a positive integer")
        if not _is_strict_int(pid) or cast(int, pid) <= 0:
            raise ValueError("RunOwnerLease pid must be a positive integer")
        if not _is_strict_int(pgid) or cast(int, pgid) < 0:
            raise ValueError("RunOwnerLease pgid must be a non-negative integer")
        if not isinstance(proc_start_token, str) or not proc_start_token.strip():
            raise ValueError("RunOwnerLease proc_start_token must be a non-empty string")
        if not isinstance(entry_source, str) or entry_source not in RUN_ENTRY_SOURCES:
            raise ValueError(f"RunOwnerLease entry_source must be one of {RUN_ENTRY_SOURCES}")
        if not isinstance(execution_mode, str) or execution_mode not in RUN_EXECUTION_MODES:
            raise ValueError(f"RunOwnerLease execution_mode must be one of {RUN_EXECUTION_MODES}")
        if not isinstance(started_at, str) or not started_at.strip():
            raise ValueError("RunOwnerLease started_at must be a non-empty string")
        if run_id is not None and not isinstance(run_id, str):
            raise ValueError("RunOwnerLease run_id must be a string or null")
        if hostname is not None and not isinstance(hostname, str):
            raise ValueError("RunOwnerLease hostname must be a string or null")

        return cls(
            schema_version=cast(int, schema_version),
            pid=cast(int, pid),
            pgid=cast(int, pgid),
            proc_start_token=proc_start_token,
            entry_source=cast(RunEntrySource, entry_source),
            execution_mode=cast(RunExecutionMode, execution_mode),
            started_at=started_at,
            run_id=run_id,
            hostname=hostname,
        )


@dataclass(frozen=True)
class ResolvedRunLiveness:
    """Deterministic liveness result derived from run.lock, lease, and archive."""

    status: ResolvedRunStatus
    lock_held: bool
    owner: RunOwnerLease | None
    can_stop: bool
    can_resume: bool
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the liveness result to a JSON-compatible dictionary."""
        return {
            "status": self.status,
            "lock_held": self.lock_held,
            "owner": self.owner.to_dict() if self.owner is not None else None,
            "can_stop": self.can_stop,
            "can_resume": self.can_resume,
            "reason": self.reason,
        }
