# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Worker mailbox and scheduler-owned service exposing role-cropped RunState views."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from corsi.contracts.interfaces import StatePermissionError
from corsi.contracts.models import (
    CandidateRecord,
    Insight,
    ScopeView,
    UnifiedDiff,
    ValScore,
)
from corsi.contracts.storage import AttemptOutcome, InsightKind, SnapshotTier
from corsi.substrate.execution.supervisor import decode, encode, publish, read
from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.snapshot_store import SnapshotError

_ERROR_MAP = {
    "StatePermissionError": StatePermissionError,
    "KeyError": KeyError,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "SnapshotError": SnapshotError,
    "OSError": OSError,
}


class StateService:
    """Scheduler-side service answering WorkerStateView queries under role cropping."""

    def __init__(self, run_state: Any, role: str) -> None:
        self._view = run_state.view_for(role)
        self._role = (role or "").strip().lower()

    def handle(self, request: Mapping[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        try:
            raw_args = request.get("args")
            args = decode(raw_args) if isinstance(raw_args, Mapping) else {}
            value = self._dispatch(str(op), args)
            return {"status": "ok", "value": encode(value)}
        except Exception as exc:
            return {
                "status": "error",
                "error_type": type(exc).__name__,
                "message": str(exc),
            }

    def _dispatch(self, op: str, args: Mapping[str, Any]) -> Any:
        if op == "record":
            return self._view.record(args["snapshot_id"])
        if op == "records":
            return self._view.records(
                tiers=tuple(args.get("tiers", ("scratch", "retained"))),
                origin_parent_id=args.get("origin_parent_id"),
                outcomes=tuple(args["outcomes"]) if args.get("outcomes") is not None else None,
                limit=args.get("limit"),
            )
        if op == "seen_diff_fingerprints":
            return sorted(self._view.seen_diff_fingerprints())
        if op == "insights":
            return self._view.insights(
                focus_paths=tuple(args.get("focus_paths", ())),
                kinds=tuple(args.get("kinds", ("pitfall", "pattern", "hypothesis"))),
                limit=int(args.get("limit", 12)),
            )
        if op == "view":
            return self._view.view(args["snapshot_id"])
        if op == "diff":
            return self._view.diff(args["snapshot_id"], against=args.get("against"))
        if op == "artifacts":
            return dict(
                self._view.artifacts(
                    args["evaluation_id"],
                    args["task_id"],
                    repetition=int(args.get("repetition", 0)),
                )
            )
        if op == "train_evaluations":
            return list(
                self._view.train_evaluations(
                    snapshot_id=args.get("snapshot_id"),
                    limit=int(args.get("limit", 20)),
                )
            )
        if op == "train_report":
            return self._view.train_report(args["evaluation_id"])
        if op == "val_score":
            return self._view.val_score(args["snapshot_id"])
        if op == "top_retained_ids":
            return self._view.top_retained_ids(
                int(args.get("limit", 1)),
                primary_metric=args.get("primary_metric"),
                direction=str(args.get("direction", "maximize")),
            )
        if op == "scope_spec":
            return self._view.scope_spec
        raise ValueError(f"Unknown RunState query operation: {op!r}")

    def __call__(self, directory: Path) -> None:
        base_dir = Path(directory)
        state_dir = base_dir / "state"
        if not state_dir.is_dir():
            return
        for path in sorted(state_dir.glob("*.request.json")):
            response = path.with_name(path.name.replace(".request.json", ".response.json"))
            if not response.exists():
                relative = path.relative_to(base_dir).as_posix()
                payload = json.loads(read_regular(base_dir, relative))
                publish(response, self.handle(payload))


class WorkerStateView:
    """Subprocess-side read-only StateView forwarding queries via the state mailbox."""

    def __init__(self, directory: str | Path, deadline: float) -> None:
        self.directory = Path(directory) / "state"
        self.directory.mkdir(exist_ok=True)
        self.deadline = float(deadline)
        self.sequence = 0
        self._lock = threading.Lock()

    def _call(self, op: str, **kwargs: Any) -> Any:
        with self._lock:
            self.sequence += 1
            seq = self.sequence
        req_path = self.directory / f"{seq:04d}.request.json"
        resp_path = self.directory / f"{seq:04d}.response.json"
        publish(req_path, {"op": op, "args": encode(kwargs)})
        cancel_marker = self.directory.parent / "cancel"
        while not resp_path.exists():
            if cancel_marker.exists():
                raise RuntimeError("Execution cancelled")
            if time.time() >= self.deadline:
                raise TimeoutError("StateView query stage deadline expired")
            time.sleep(0.01)
        payload = read(resp_path)
        if payload.get("status") != "ok":
            error_type = _ERROR_MAP.get(str(payload.get("error_type")), RuntimeError)
            raise error_type(str(payload.get("message", "StateView query failed")))
        return decode(payload["value"])

    def record(self, snapshot_id: str) -> CandidateRecord:
        return self._call("record", snapshot_id=snapshot_id)

    def records(
        self,
        *,
        tiers: tuple[SnapshotTier, ...] = ("scratch", "retained"),
        origin_parent_id: str | None = None,
        outcomes: tuple[AttemptOutcome, ...] | None = None,
        limit: int | None = None,
    ) -> tuple[CandidateRecord, ...]:
        return tuple(
            self._call(
                "records",
                tiers=tuple(tiers),
                origin_parent_id=origin_parent_id,
                outcomes=tuple(outcomes) if outcomes is not None else None,
                limit=limit,
            )
        )

    def seen_diff_fingerprints(self) -> frozenset[str]:
        return frozenset(self._call("seen_diff_fingerprints"))

    def insights(
        self,
        *,
        focus_paths: Sequence[str] = (),
        kinds: tuple[InsightKind, ...] = ("pitfall", "pattern", "hypothesis"),
        limit: int = 12,
    ) -> tuple[Insight, ...]:
        return tuple(
            self._call(
                "insights",
                focus_paths=tuple(focus_paths),
                kinds=tuple(kinds),
                limit=limit,
            )
        )

    def view(self, snapshot_id: str) -> ScopeView:
        return self._call("view", snapshot_id=snapshot_id)

    def diff(self, snapshot_id: str, *, against: str | None = None) -> UnifiedDiff:
        return self._call("diff", snapshot_id=snapshot_id, against=against)

    def artifacts(self, evaluation_id: str, task_id: str, *, repetition: int = 0) -> Mapping[str, str]:
        return self._call("artifacts", evaluation_id=evaluation_id, task_id=task_id, repetition=repetition)

    def train_evaluations(self, snapshot_id: str | None = None, *, limit: int = 20) -> tuple[Mapping[str, Any], ...]:
        return tuple(self._call("train_evaluations", snapshot_id=snapshot_id, limit=limit))

    def train_report(self, evaluation_id: str) -> Mapping[str, Any] | None:
        return self._call("train_report", evaluation_id=evaluation_id)

    def val_score(self, snapshot_id: str) -> ValScore | None:
        return self._call("val_score", snapshot_id=snapshot_id)

    def top_retained_ids(
        self,
        limit: int = 1,
        *,
        primary_metric: str | None = None,
        direction: str = "maximize",
    ) -> tuple[str, ...]:
        return tuple(
            self._call(
                "top_retained_ids",
                limit=limit,
                primary_metric=primary_metric,
                direction=direction,
            )
        )

    @property
    def scope_spec(self) -> Any:
        return self._call("scope_spec")
