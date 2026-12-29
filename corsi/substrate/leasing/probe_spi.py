# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hardware-agnostic ResourceProbe SPI, ResourceRequest/Snapshot models, and wild-process helpers."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol


class ProbeError(RuntimeError):
    """Raised whenever an external resource probe fails or returns invalid data (Fail-Closed)."""


class ResourceBusyError(RuntimeError):
    """Raised when requested resources are healthy and feasible, but currently occupied."""

    wait_reason = "resource_lease_busy"


@dataclass(frozen=True)
class ResourceRequest:
    """Declarative request for exclusive hardware or stateful evaluation resources."""

    domain: str
    count: int = 1
    affinity_group: str | None = None
    allowed_ids: Sequence[str] | None = None
    claim_pool: str | None = None
    # P2 declarative reservation slots
    host_id: str | None = None
    device_type: str | None = None
    gang_size: int | None = None
    topology_hint: str | None = None
    preemptible: bool = False
    logical: bool = False


@dataclass(frozen=True)
class ResourceSnapshot:
    """Observed point-in-time hardware/resource state from an external probe."""

    resource_id: str
    healthy: bool
    used_ratio: float
    free_memory_mb: float
    total_memory_mb: float = 0.0
    active_pids: tuple[int, ...] = ()
    foreign_occupied: bool = False
    adopted_occupied: bool = False
    host_id: str = "local"
    device_type: str = ""


class ResourceProbe(Protocol):
    """SPI for querying real external resource state (strictly Fail-Closed)."""

    domain: str

    def inspect(self, allowed_ids: Sequence[str] | None = None) -> Sequence[ResourceSnapshot]:
        """Query external truth; failures or timeouts MUST raise ProbeError."""

    def verify_released(self, resource_id: str, expected_pids: Sequence[int]) -> bool:
        """Confirm expected processes exited and resource utilization returned to idle baseline."""


class ResourceLeaseManager(Protocol):
    """SPI for fenced exclusive resource acquisition, renewal, and verified release."""

    def acquire(
        self,
        execution_id: str,
        owner_id: str,
        req: ResourceRequest,
        ttl_sec: float,
    ) -> tuple[int, tuple[str, ...]]:
        """Atomically acquire leases and return (lease_generation, assigned_resource_ids)."""

    def renew(self, execution_id: str, owner_id: str, lease_generation: int, ttl_sec: float) -> None:
        """Renew lease TTL with fencing validation."""

    def release_after_verify(
        self,
        execution_id: str,
        owner_id: str,
        lease_generation: int,
        probe: ResourceProbe,
    ) -> bool:
        """Release lease only after probe.verify_released confirms clean state."""


def default_pid_uid(pid: int) -> int | None:
    """Look up the owning UID of a process without signaling it."""
    stat_path = f"/proc/{pid}"
    if os.path.exists(stat_path):
        try:
            return os.stat(stat_path).st_uid
        except OSError:
            return None
    ps_bin = shutil.which("ps", path=os.defpath)
    if ps_bin is None:
        return None
    try:
        proc = subprocess.run(
            [ps_bin, "-o", "uid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=1.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    raw = proc.stdout.strip()
    return int(raw) if proc.returncode == 0 and raw.isdigit() else None


def classify_wild_pids(
    pids: Sequence[int],
    managed_pids: frozenset[int],
    uid_lookup: Callable[[int], int | None],
    current_uid: int,
) -> tuple[bool, bool]:
    """Classify non-managed PIDs into (adopted_occupied, foreign_occupied) without killing."""
    adopted = False
    foreign = False
    for pid in pids:
        if pid in managed_pids:
            continue
        owner_uid = uid_lookup(pid)
        if owner_uid is None or owner_uid != current_uid:
            foreign = True
        else:
            adopted = True
    return adopted, foreign


def run_probe_command(
    executable_name: str,
    args: Sequence[str],
    *,
    timeout: float,
) -> str:
    """Execute a hardware probe binary by resolved path and fail closed on any error."""
    binary = shutil.which(executable_name)
    if binary is None:
        raise ProbeError(f"Resource probe binary not found: {executable_name}")
    try:
        result = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProbeError(f"Probe command {executable_name} failed: {exc}") from exc
    if result.returncode != 0:
        raise ProbeError(f"Probe command {executable_name} exited with {result.returncode}")
    return result.stdout
