# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Ascend NPU ResourceProbe adapter backed by npu-smi info."""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence

from corsi.substrate.leasing.probe_spi import (
    ProbeError,
    ResourceSnapshot,
    classify_wild_pids,
    default_pid_uid,
    run_probe_command,
)


class AscendNpuProbe:
    """Fail-Closed ResourceProbe for Huawei Ascend NPUs backed by npu-smi info."""

    domain = "ascend_npu"

    def __init__(
        self,
        *,
        runner: Callable[[], str] | None = None,
        query_timeout_sec: float = 10.0,
        uid_lookup: Callable[[int], int | None] = default_pid_uid,
        managed_pids_provider: Callable[[], Sequence[int]] | None = None,
        idle_used_ratio_threshold: float = 0.05,
        idle_memory_used_mb_threshold: float = 1024.0,
        host_id: str = "local",
    ) -> None:
        self._runner = runner
        self.query_timeout_sec = query_timeout_sec
        self._uid_lookup = uid_lookup
        self._managed_pids_provider = managed_pids_provider
        self.idle_used_ratio_threshold = idle_used_ratio_threshold
        self.idle_memory_used_mb_threshold = idle_memory_used_mb_threshold
        self.host_id = host_id
        self._current_uid = os.getuid() if hasattr(os, "getuid") else 0

    def _query_raw(self) -> str:
        if self._runner is not None:
            try:
                return self._runner()
            except ProbeError:
                raise
            except Exception as exc:
                raise ProbeError(f"Ascend NPU probe failed: {exc}") from exc
        return run_probe_command("npu-smi", ["info"], timeout=self.query_timeout_sec)

    @staticmethod
    def parse_npu_smi(text: str) -> list[dict[str, object]]:
        """Parse npu-smi two-line card status rows and process table rows."""
        if not isinstance(text, str) or not text.strip():
            raise ProbeError("Ascend NPU probe output is empty")
        cards: dict[str, dict[str, object]] = {}
        current_id: str | None = None
        current_type = ""
        current_healthy = False
        memory_row = re.compile(
            r"([0-9]+(?:\.[0-9]+)?)\s+([0-9]+)\s*/\s*([0-9]+)\s+([0-9]+)\s*/\s*([0-9]+)"
        )
        for line in text.splitlines():
            columns = [s.strip() for s in line.split("|")[1:-1]]
            if len(columns) != 4:
                continue
            is_card_header = columns[0].isdigit() and bool(columns[1]) and not columns[1].isdigit()
            if is_card_header and columns[2]:
                current_id = columns[0]
                current_type = columns[1]
                current_healthy = columns[2] == "OK"
                if not current_healthy:
                    cards[current_id] = {
                        "resource_id": current_id,
                        "device_type": current_type,
                        "healthy": False,
                        "used_ratio": 1.0,
                        "free_memory_mb": 0.0,
                        "total_memory_mb": 0.0,
                        "pids": [],
                    }
                    current_id = None
                continue
            col0_parts = columns[0].split()
            if col0_parts and all(part.isdigit() for part in col0_parts) and columns[1].isdigit():
                npu_id = col0_parts[0]
                card = cards.get(npu_id)
                if card is not None:
                    card["pids"].append(int(columns[1]))
                continue
            if current_id is None or not columns[2]:
                continue
            if columns[0] or columns[1]:
                continue
            match = memory_row.fullmatch(columns[3])
            if match:
                utilization, _, _, used_mb, total_mb = map(float, match.groups())
                if 0 <= utilization <= 100 and 0 <= used_mb <= total_mb and total_mb > 0:
                    cards[current_id] = {
                        "resource_id": current_id,
                        "device_type": current_type,
                        "healthy": current_healthy,
                        "used_ratio": utilization / 100.0,
                        "free_memory_mb": total_mb - used_mb,
                        "total_memory_mb": total_mb,
                        "pids": [],
                    }
            current_id = None
        if not cards:
            raise ProbeError("Ascend NPU probe produced no usable device rows")
        return list(cards.values())

    def inspect(self, allowed_ids: Sequence[str] | None = None) -> list[ResourceSnapshot]:
        rows = self.parse_npu_smi(self._query_raw())
        allowed_set = None if allowed_ids is None else {str(item) for item in allowed_ids}
        managed_pids = (
            frozenset(int(p) for p in self._managed_pids_provider())
            if self._managed_pids_provider is not None
            else frozenset()
        )
        snapshots: list[ResourceSnapshot] = []
        for row in rows:
            rid = str(row["resource_id"])
            if allowed_set is not None and rid not in allowed_set:
                continue
            pids = tuple(int(p) for p in row["pids"])
            adopted, foreign = classify_wild_pids(pids, managed_pids, self._uid_lookup, self._current_uid)
            snapshots.append(
                ResourceSnapshot(
                    resource_id=rid,
                    healthy=bool(row["healthy"]),
                    used_ratio=float(row["used_ratio"]),
                    free_memory_mb=float(row["free_memory_mb"]),
                    total_memory_mb=float(row["total_memory_mb"]),
                    active_pids=pids,
                    foreign_occupied=foreign,
                    adopted_occupied=adopted,
                    host_id=self.host_id,
                    device_type=str(row["device_type"]),
                )
            )
        return snapshots

    def verify_released(self, resource_id: str, expected_pids: Sequence[int]) -> bool:
        snapshots = self.inspect([resource_id])
        if not snapshots:
            raise ProbeError(f"Ascend NPU {resource_id} disappeared during release verification")
        snap = snapshots[0]
        if not snap.healthy:
            return False
        expected_set = {int(p) for p in expected_pids}
        if expected_set & set(snap.active_pids):
            return False
        used_mb = max(0.0, snap.total_memory_mb - snap.free_memory_mb)
        if used_mb > self.idle_memory_used_mb_threshold:
            return False
        if snap.used_ratio > self.idle_used_ratio_threshold:
            return False
        return True
