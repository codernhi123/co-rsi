# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Durable explicit retention pin ledger for snapshots and shared blobs."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from filelock import FileLock

from corsi.contracts.storage import PinReason, PinRecord, PinTargetKind
from corsi.substrate.storage._archive_storage import durable_publish, encode_json


class PinRegistry:
    """Thread- and process-safe registry of explicit snapshot and blob pins."""

    def __init__(self, pins_path: str | Path, *, run_id: str | None = None) -> None:
        self.path = Path(pins_path).resolve()
        self.run_id = run_id

    @staticmethod
    def _compute_pin_id(
        target_kind: PinTargetKind,
        target_id: str,
        reason: PinReason,
        owner: str,
        run_id: str | None,
    ) -> str:
        run_key = run_id or ""
        return hashlib.sha256(f"{run_key}:{target_kind}:{target_id}:{reason}:{owner}".encode()).hexdigest()

    def _load_unlocked(self) -> list[PinRecord]:
        if not self.path.is_file():
            return []
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        if payload.get("schema_version") != 1 or not isinstance(payload.get("pins"), list):
            raise ValueError(f"Invalid pin registry format: {self.path}")
        return [PinRecord.from_dict(row) for row in payload["pins"]]

    def _save_unlocked(self, records: list[PinRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "pins": [row.to_dict() for row in sorted(records, key=lambda r: r.pin_id)],
        }
        durable_publish(self.path, encode_json(payload), replace=True)

    def _lock(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return FileLock(str(self.path) + ".lock")

    def pin(
        self,
        target_kind: PinTargetKind,
        target_id: str,
        *,
        reason: PinReason,
        owner: str,
        run_id: str | None = None,
    ) -> PinRecord:
        effective_run = run_id if run_id is not None else self.run_id
        pin_id = self._compute_pin_id(target_kind, target_id, reason, owner, effective_run)
        candidate = PinRecord(
            pin_id=pin_id,
            target_kind=target_kind,
            target_id=target_id,
            reason=reason,
            owner=owner,
            created_at=time.time(),
            run_id=effective_run,
        )
        with self._lock():
            records = self._load_unlocked()
            for existing in records:
                if existing.pin_id == pin_id:
                    return existing
            records.append(candidate)
            self._save_unlocked(records)
            return candidate

    def unpin(self, pin_id: str) -> bool:
        with self._lock():
            records = self._load_unlocked()
            kept = [row for row in records if row.pin_id != pin_id]
            if len(kept) == len(records):
                return False
            self._save_unlocked(kept)
            return True

    def unpin_owner(self, owner: str, *, run_id: str | None = None) -> int:
        effective_run = run_id if run_id is not None else self.run_id
        with self._lock():
            records = self._load_unlocked()
            kept = [
                row
                for row in records
                if not (row.owner == owner and (effective_run is None or row.run_id == effective_run))
            ]
            removed = len(records) - len(kept)
            if removed:
                self._save_unlocked(kept)
            return removed

    def list_pins(
        self,
        *,
        target_kind: PinTargetKind | None = None,
        run_id: str | None = None,
    ) -> tuple[PinRecord, ...]:
        with self._lock():
            records = self._load_unlocked()
        return tuple(
            row
            for row in records
            if (target_kind is None or row.target_kind == target_kind) and (run_id is None or row.run_id == run_id)
        )

    def promote_pin(
        self,
        target_kind: PinTargetKind,
        target_id: str,
        *,
        scratch_owner: str,
        retained_owner: str,
        run_id: str | None = None,
    ) -> PinRecord:
        """Atomically upgrade an active_scratch lease to a retained_lineage pin."""
        effective_run = run_id if run_id is not None else self.run_id
        retained_id = self._compute_pin_id(target_kind, target_id, "retained_lineage", retained_owner, effective_run)
        candidate = PinRecord(
            pin_id=retained_id,
            target_kind=target_kind,
            target_id=target_id,
            reason="retained_lineage",
            owner=retained_owner,
            created_at=time.time(),
            run_id=effective_run,
        )
        with self._lock():
            records = self._load_unlocked()
            kept: list[PinRecord] = []
            for row in records:
                is_matching_scratch = (
                    row.target_kind == target_kind
                    and row.target_id == target_id
                    and row.reason == "active_scratch"
                    and row.owner == scratch_owner
                    and (effective_run is None or row.run_id == effective_run)
                )
                if not is_matching_scratch:
                    kept.append(row)
            for existing in kept:
                if existing.pin_id == retained_id:
                    if len(kept) != len(records):
                        self._save_unlocked(kept)
                    return existing
            kept.append(candidate)
            self._save_unlocked(kept)
            return candidate

    def pinned_ids(
        self,
        target_kind: PinTargetKind,
        *,
        run_id: str | None = None,
        all_runs: bool = True,
    ) -> set[str]:
        effective_run = None if all_runs else (run_id if run_id is not None else self.run_id)
        return {row.target_id for row in self.list_pins(target_kind=target_kind, run_id=effective_run)}
