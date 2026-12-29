# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cross-module storage contracts for workspace leases and retention pins."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

LeaseState = Literal["provisioning", "active", "releasing", "released", "abandoned"]
PinTargetKind = Literal["snapshot", "blob"]
PinReason = Literal["seed", "promoted", "evaluation", "merge_pool", "manual", "active_scratch", "retained_lineage"]
SnapshotTier = Literal["scratch", "retained"]
AttemptOutcome = Literal["in_progress", "rejected_by_filter", "failed_rollout", "rejected_by_gate", "retained"]
InsightKind = Literal["pitfall", "pattern", "hypothesis"]

_VALID_LEASE_STATES = frozenset({"provisioning", "active", "releasing", "released", "abandoned"})
_VALID_PIN_KINDS = frozenset({"snapshot", "blob"})
_VALID_PIN_REASONS = frozenset(
    {"seed", "promoted", "evaluation", "merge_pool", "manual", "active_scratch", "retained_lineage"}
)


def _require_nonempty_str(value: object, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a nonempty string")
    return value


def _optional_str(value: object, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a nonempty string or None")
    return value


def _require_finite_number(value: object, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{field} must be a finite number")
    return float(value)


@dataclass(frozen=True)
class WorkspaceLease:
    """Authoritative lease metadata tracking an isolated candidate workspace."""

    lease_id: str
    execution_id: str | None
    parent_id: str
    path: str
    owner_pid: int
    host_boot_id: str | None
    created_at: float
    state: LeaseState
    artifact_globs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require_nonempty_str(self.lease_id, "WorkspaceLease.lease_id")
        _optional_str(self.execution_id, "WorkspaceLease.execution_id")
        _require_nonempty_str(self.parent_id, "WorkspaceLease.parent_id")
        _require_nonempty_str(self.path, "WorkspaceLease.path")
        if isinstance(self.owner_pid, bool) or not isinstance(self.owner_pid, int) or self.owner_pid <= 0:
            raise ValueError("WorkspaceLease.owner_pid must be a positive integer")
        _optional_str(self.host_boot_id, "WorkspaceLease.host_boot_id")
        _require_finite_number(self.created_at, "WorkspaceLease.created_at")
        if self.state not in _VALID_LEASE_STATES:
            raise ValueError(f"Unsupported WorkspaceLease.state: {self.state!r}")
        if not isinstance(self.artifact_globs, (tuple, list)) or any(
            not isinstance(item, str) or not item for item in self.artifact_globs
        ):
            raise ValueError("WorkspaceLease.artifact_globs must contain nonempty strings")
        object.__setattr__(self, "artifact_globs", tuple(self.artifact_globs))

    def to_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "execution_id": self.execution_id,
            "parent_id": self.parent_id,
            "path": self.path,
            "owner_pid": self.owner_pid,
            "host_boot_id": self.host_boot_id,
            "created_at": self.created_at,
            "state": self.state,
            "artifact_globs": list(self.artifact_globs),
        }

    @classmethod
    def from_dict(cls, mapping: dict[str, Any]) -> WorkspaceLease:
        if not isinstance(mapping, dict):
            raise ValueError("WorkspaceLease payload must be a JSON object")
        return cls(
            lease_id=mapping["lease_id"],
            execution_id=mapping.get("execution_id"),
            parent_id=mapping["parent_id"],
            path=mapping["path"],
            owner_pid=mapping["owner_pid"],
            host_boot_id=mapping.get("host_boot_id"),
            created_at=float(mapping["created_at"]),
            state=mapping["state"],
            artifact_globs=tuple(mapping.get("artifact_globs") or ()),
        )


@dataclass(frozen=True)
class PinRecord:
    """Explicit retention root protecting snapshots or blobs across runs and GC."""

    pin_id: str
    target_kind: PinTargetKind
    target_id: str
    reason: PinReason
    owner: str
    created_at: float
    run_id: str | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.pin_id, "PinRecord.pin_id")
        if self.target_kind not in _VALID_PIN_KINDS:
            raise ValueError(f"Unsupported PinRecord.target_kind: {self.target_kind!r}")
        _require_nonempty_str(self.target_id, "PinRecord.target_id")
        if self.reason not in _VALID_PIN_REASONS:
            raise ValueError(f"Unsupported PinRecord.reason: {self.reason!r}")
        _require_nonempty_str(self.owner, "PinRecord.owner")
        _require_finite_number(self.created_at, "PinRecord.created_at")
        _optional_str(self.run_id, "PinRecord.run_id")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "pin_id": self.pin_id,
            "target_kind": self.target_kind,
            "target_id": self.target_id,
            "reason": self.reason,
            "owner": self.owner,
            "created_at": self.created_at,
        }
        if self.run_id is not None:
            payload["run_id"] = self.run_id
        return payload

    @classmethod
    def from_dict(cls, mapping: dict[str, Any]) -> PinRecord:
        if not isinstance(mapping, dict):
            raise ValueError("PinRecord payload must be a JSON object")
        return cls(
            pin_id=mapping["pin_id"],
            target_kind=mapping["target_kind"],
            target_id=mapping["target_id"],
            reason=mapping["reason"],
            owner=mapping["owner"],
            created_at=float(mapping["created_at"]),
            run_id=mapping.get("run_id"),
        )


@runtime_checkable
class StateView(Protocol):
    """Role-scoped read-only projection of RunState mounted on ``ctx.state``."""

    def record(self, snapshot_id: str) -> Any:
        ...

    def records(
        self,
        *,
        tiers: tuple[SnapshotTier, ...] = ("scratch", "retained"),
        origin_parent_id: str | None = None,
        outcomes: tuple[AttemptOutcome, ...] | None = None,
        limit: int | None = None,
    ) -> tuple[Any, ...]:
        ...

    def seen_diff_fingerprints(self) -> frozenset[str]:
        ...

    def insights(
        self,
        *,
        focus_paths: Sequence[str] = (),
        kinds: tuple[InsightKind, ...] = ("pitfall", "pattern", "hypothesis"),
        limit: int = 12,
    ) -> tuple[Any, ...]:
        ...

    def view(self, snapshot_id: str) -> Any:
        ...

    def diff(self, snapshot_id: str, *, against: str | None = None) -> Any:
        ...

    def artifacts(self, evaluation_id: str, task_id: str, *, repetition: int = 0) -> Mapping[str, str]:
        ...

    def train_evaluations(self, snapshot_id: str | None = None, *, limit: int = 20) -> tuple[Mapping[str, Any], ...]:
        ...

    def train_report(self, evaluation_id: str) -> Mapping[str, Any] | None:
        ...

    def val_score(self, snapshot_id: str) -> Any:
        ...

    def top_retained_ids(
        self,
        limit: int = 1,
        *,
        primary_metric: str | None = None,
        direction: str = "maximize",
    ) -> tuple[str, ...]:
        ...

    @property
    def scope_spec(self) -> Any:
        ...
