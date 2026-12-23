# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""NVIDIA GPU ResourceProbe adapter backed by nvidia-smi."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence

from corsi.substrate.leasing.probe_spi import (
    ProbeError,
    ResourceSnapshot,
    classify_wild_pids,
    default_pid_uid,
    run_probe_command,
)


class NvidiaGpuProbe:
    """Fail-Closed ResourceProbe for NVIDIA GPUs backed by nvidia-smi."""

    domain = "nvidia_gpu"

    def __init__(
        self,
        *,
        runner: Callable[[], tuple[str, str]] | None = None,
        query_timeout_sec: float = 10.0,
        uid_lookup: Callable[[int], int | None] = default_pid_uid,
        managed_pids_provider: Callable[[], Sequence[int]] | None = None,
        idle_used_ratio_threshold: float = 0.05,
        idle_memory_used_mb_threshold: float = 512.0,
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

    def _query_raw(self) -> tuple[str, str]:
        if self._runner is not None:
            try:
                return self._runner()
            except ProbeError:
                raise
            except Exception as exc:
                raise ProbeError(f"NVIDIA GPU probe failed: {exc}") from exc
        gpu_csv = run_probe_command(
            "nvidia-smi",
            ["--query-gpu=index,name,uuid,utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            timeout=self.query_timeout_sec,
        )
        apps_csv = run_probe_command(
            "nvidia-smi",
            ["--query-compute-apps=gpu_uuid,pid,used_memory", "--format=csv,noheader,nounits"],
            timeout=self.query_timeout_sec,
        )
        return gpu_csv, apps_csv

    @staticmethod
    def parse_nvidia_smi(gpu_csv: str, apps_csv: str = "") -> list[dict[str, object]]:
        if not isinstance(gpu_csv, str) or not gpu_csv.strip():
            raise ProbeError("NVIDIA GPU probe output is empty")
        uuid_to_id: dict[str, str] = {}
        cards: dict[str, dict[str, object]] = {}
        for line in gpu_csv.splitlines():
            if not line.strip():
                continue
            parts = [part.strip() for part in line.split(",")]
            if len(parts) < 6 or not parts[0].isdigit():
                raise ProbeError(f"Malformed nvidia-smi GPU row: {line!r}")
            rid, name, gpu_uuid = parts[0], parts[1], parts[2]
            try:
                util = float(parts[3])
                used_mb = float(parts[4])
                total_mb = float(parts[5])
            except ValueError as exc:
                raise ProbeError(f"Non-numeric nvidia-smi metric in row: {line!r}") from exc
            healthy = total_mb > 0 and 0 <= util <= 100 and 0 <= used_mb <= total_mb
            uuid_to_id[gpu_uuid] = rid
            cards[rid] = {
                "resource_id": rid,
                "device_type": name,
                "healthy": healthy,
                "used_ratio": max(0.0, min(1.0, util / 100.0)) if healthy else 1.0,
                "free_memory_mb": max(0.0, total_mb - used_mb) if healthy else 0.0,
                "total_memory_mb": total_mb if healthy else 0.0,
                "pids": [],
            }
        for line in apps_csv.splitlines():
            if not line.strip():
                continue
            parts = [part.strip() for part in line.split(",")]
            if len(parts) < 2 or not parts[1].isdigit():
                continue
            rid = uuid_to_id.get(parts[0])
            if rid is not None:
                cards[rid]["pids"].append(int(parts[1]))
        if not cards:
            raise ProbeError("NVIDIA GPU probe produced no GPU rows")
        return list(cards.values())

    def inspect(self, allowed_ids: Sequence[str] | None = None) -> list[ResourceSnapshot]:
        gpu_csv, apps_csv = self._query_raw()
        rows = self.parse_nvidia_smi(gpu_csv, apps_csv)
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
            raise ProbeError(f"NVIDIA GPU {resource_id} disappeared during release verification")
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
