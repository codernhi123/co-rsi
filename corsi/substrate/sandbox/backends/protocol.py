# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""V1 SandboxBackend protocol, ExecutionRecord state machine, and copy-out sanitizer."""

from __future__ import annotations

import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import urlsplit

from corsi.contracts.acp import StdioStream
from corsi.substrate.sandbox.errors import SandboxError as SandboxError
from corsi.substrate.sandbox.errors import SandboxUnavailableError as SandboxUnavailableError
from corsi.substrate.sandbox.payload import sanitize_copy_out_tar as sanitize_copy_out_tar

IsolationLevel = Literal["os_light", "runc", "runsc", "microvm"]
NetworkMode = Literal["no-network", "egress-gateway"]
ExecutionRole = Literal["candidate", "verifier", "oracle"]
VaultReachability = Literal["loopback", "container_bridge", "external"]

ISOLATION_RANK: dict[str, int] = {
    "os_light": 1,
    "runc": 2,
    "runsc": 3,
    "microvm": 4,
}


class ExecutionState(StrEnum):
    """Lifecycle states of a managed sandbox execution."""

    PREFLIGHT_CHECKING = "PREFLIGHT_CHECKING"
    FAILED_PREFLIGHT = "FAILED_PREFLIGHT"
    PENDING_CREATE = "PENDING_CREATE"
    CANCELLED_TOMBSTONE = "CANCELLED_TOMBSTONE"
    RUNNING = "RUNNING"
    COLLECTING_ARTIFACTS = "COLLECTING_ARTIFACTS"
    DESTROYING = "DESTROYING"
    CLEANUP_CONFIRMED = "CLEANUP_CONFIRMED"


_VALID_TRANSITIONS: dict[ExecutionState, frozenset[ExecutionState]] = {
    ExecutionState.PREFLIGHT_CHECKING: frozenset({ExecutionState.FAILED_PREFLIGHT, ExecutionState.PENDING_CREATE}),
    ExecutionState.FAILED_PREFLIGHT: frozenset(),
    ExecutionState.PENDING_CREATE: frozenset(
        {ExecutionState.CANCELLED_TOMBSTONE, ExecutionState.RUNNING, ExecutionState.DESTROYING}
    ),
    ExecutionState.CANCELLED_TOMBSTONE: frozenset(),
    ExecutionState.RUNNING: frozenset({ExecutionState.COLLECTING_ARTIFACTS, ExecutionState.DESTROYING}),
    ExecutionState.COLLECTING_ARTIFACTS: frozenset({ExecutionState.DESTROYING}),
    ExecutionState.DESTROYING: frozenset({ExecutionState.CLEANUP_CONFIRMED}),
    ExecutionState.CLEANUP_CONFIRMED: frozenset(),
}


@dataclass
class ExecutionRecord:
    """Persistent execution ledger record supporting V1 state transitions and future slots."""

    run_id: str
    execution_id: str
    role: ExecutionRole
    request_digest: str
    deadline_at: float
    cleanup_confirmed: bool = False
    state: ExecutionState = ExecutionState.PREFLIGHT_CHECKING
    backend_type: str = ""
    isolation_level: IsolationLevel = "runc"
    handle_id: str | None = None
    remote_instance_id: str | None = None
    idempotency_key: str | None = None
    run_scope: str | None = None

    def transition_to(self, new_state: ExecutionState) -> None:
        """Advance state along allowed transitions; raise ValueError on illegal jumps."""
        allowed = _VALID_TRANSITIONS[self.state]
        if new_state not in allowed:
            raise ValueError(f"Illegal ExecutionState transition: {self.state.value} -> {new_state.value}")
        self.state = new_state
        if new_state == ExecutionState.CLEANUP_CONFIRMED:
            self.cleanup_confirmed = True

    def to_dict(self) -> dict[str, object]:
        """Serialize execution record fields cleanly for persistence or view projection."""
        return {
            "run_id": self.run_id,
            "execution_id": self.execution_id,
            "role": self.role,
            "request_digest": self.request_digest,
            "deadline_at": self.deadline_at,
            "cleanup_confirmed": self.cleanup_confirmed,
            "state": self.state.value,
            "backend_type": self.backend_type,
            "isolation_level": self.isolation_level,
            "handle_id": self.handle_id,
            "remote_instance_id": self.remote_instance_id,
            "idempotency_key": self.idempotency_key,
            "run_scope": self.run_scope,
        }


@dataclass(frozen=True)
class BackendCapabilities:
    """Static and probed capability descriptor advertised by a SandboxBackend."""

    backend_type: str
    isolation_level: IsolationLevel
    supports_offline_nic_removal: bool
    supports_cgroup_v2_memory_current: bool
    supports_snapshot_resume: bool
    supports_enforced_egress_gateway: bool = False
    supports_host_bind_mounts: bool = False
    vault_reachability: VaultReachability | None = None

    @property
    def effective_vault_reachability(self) -> VaultReachability:
        """Resolve how sandbox workloads reach host-side EgressVaultServer."""
        if self.vault_reachability is not None:
            return self.vault_reachability
        if self.backend_type.startswith("docker_"):
            return "container_bridge"
        return "loopback"


def _is_valid_number(value: object, *, strictly_positive: bool = False) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    num = float(value)
    return math.isfinite(num) and (num > 0 if strictly_positive else num >= 0)


def _is_nonneg_int(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


@dataclass(frozen=True)
class BackendCapacity:
    """Point-in-time dynamic resource availability reported by CapacityProbeCapable."""

    backend_type: str
    available_cpu_cores: float | None = None
    available_memory_bytes: int | None = None
    available_gpu_count: int | None = None
    available_slots: int | None = None
    active_executions: int = 0
    queue_depth: int = 0
    node_id: str | None = None
    cached_images: tuple[str, ...] = ()
    sampled_at: float = field(default_factory=time.time)
    healthy: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.backend_type, str) or not self.backend_type.strip():
            raise ValueError("BackendCapacity.backend_type must be a non-empty string")
        if self.available_cpu_cores is not None and not _is_valid_number(self.available_cpu_cores):
            raise ValueError("BackendCapacity.available_cpu_cores must be finite and >= 0")
        for field_name, value in (
            ("available_memory_bytes", self.available_memory_bytes),
            ("available_gpu_count", self.available_gpu_count),
            ("available_slots", self.available_slots),
        ):
            if value is not None and not _is_nonneg_int(value):
                raise ValueError(f"BackendCapacity.{field_name} must be an integer >= 0")
        for field_name, value in (
            ("active_executions", self.active_executions),
            ("queue_depth", self.queue_depth),
        ):
            if not _is_nonneg_int(value):
                raise ValueError(f"BackendCapacity.{field_name} must be an integer >= 0")
        if self.node_id is not None and (not isinstance(self.node_id, str) or not self.node_id.strip()):
            raise ValueError("BackendCapacity.node_id must be non-empty when set")
        if not _is_valid_number(self.sampled_at, strictly_positive=True):
            raise ValueError("BackendCapacity.sampled_at must be a finite positive timestamp")
        if not isinstance(self.healthy, bool):
            raise ValueError("BackendCapacity.healthy must be a boolean")
        for img in self.cached_images:
            if not isinstance(img, str) or not img.strip() or "\x00" in img:
                raise ValueError("BackendCapacity.cached_images must contain non-empty strings")


@dataclass(frozen=True)
class MountSpec:
    """Declarative read-only or writable mount specification for a SandboxBackend."""

    source: str
    target: str
    read_only: bool = True
    kind: Literal["bind", "volume"] = "bind"


@dataclass(frozen=True)
class SandboxSpec:
    """Normalized resource and isolation specification passed to SandboxBackend."""

    run_id: str
    execution_id: str
    role: ExecutionRole
    isolation_level: IsolationLevel
    network_mode: NetworkMode
    cpu_quota_cores: float | None = None
    memory_limit_bytes: int | None = None
    pids_limit: int = 512
    allowed_domains: Sequence[str] = ()
    env_whitelist: Mapping[str, str] = field(default_factory=dict)
    denied_paths: Sequence[str] = ()
    proxy_port: int | None = None
    image: str | None = None
    mounts: Sequence[MountSpec] = ()
    egress_endpoint: str | None = None
    egress_token: str | None = None
    working_dir: str = "/tmp/workspace"
    result_paths: Sequence[str] = ()

    def effective_egress_endpoint(self) -> str | None:
        """Resolve normalized HTTP proxy/vault endpoint across legacy proxy_port and V2 egress_endpoint."""
        if self.egress_endpoint:
            return self.egress_endpoint.strip()
        if self.proxy_port is not None:
            return f"http://127.0.0.1:{self.proxy_port}"
        return None

    def effective_proxy_port(self) -> int | None:
        """Resolve numeric proxy port across legacy proxy_port and V2 egress_endpoint."""
        if self.proxy_port is not None:
            return int(self.proxy_port)
        if self.egress_endpoint:
            return urlsplit(self.egress_endpoint).port
        return None


@dataclass(frozen=True)
class ExecResult:
    """Normalized execution output from any SandboxBackend or TerminalSession."""

    command_id: str
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    peak_memory_bytes: int | None
    timed_out: bool


class CopyOutRejected(ValueError):
    """Candidate content violates the copy-out policy, not a transport or backend failure."""


class SandboxBackend(Protocol):
    """Unified async sandbox backend protocol shared by os_light, container, and optional slots."""

    async def preflight(self, required_level: IsolationLevel) -> None:
        """Run lightweight static checks plus a minimal verify_exec probe; raise SandboxUnavailableError."""

    def capabilities(self) -> BackendCapabilities:
        ...

    async def create(self, spec: SandboxSpec) -> str:
        ...

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        ...

    async def exec(
        self,
        handle_id: str,
        argv: Sequence[str],
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        ...

    async def copy_out(
        self, handle_id: str, paths: Sequence[str], *, allow_nested_git: bool = False
    ) -> tuple[bytes, dict]:
        """Return sanitized tar and digests. Default exports forbid nested Git metadata.

        Snapshot backends may opt into complete workspace handoff with allow_nested_git:
        preserve the workspace root and directories, raise CopyOutRejected on unsafe
        or oversized content. Unsupported backends must refuse the opt-in.
        """

    async def destroy(self, handle_id: str) -> bool:
        """Destroy sandbox resources and confirm absence before returning True."""


@runtime_checkable
class SnapshotCapable(Protocol):
    """Optional capability for backends supporting point-in-time snapshot and offline clone."""

    async def snapshot(self, handle_id: str) -> str:
        """Capture an immutable point-in-time snapshot identifier for handle_id."""

    async def create_offline_from_snapshot(self, snapshot_id: str, spec: SandboxSpec) -> str:
        """Restore snapshot_id into a new strictly offline sandbox handle."""

    async def delete_snapshot(self, snapshot_id: str) -> bool:
        """Delete a point-in-time snapshot; return True if deleted or False if already absent."""


@runtime_checkable
class ImageBuildCapable(Protocol):
    """Optional capability for backends capable of building frozen environment images."""

    async def build_image(self, context_dir: Path, *, dockerfile: str = "Dockerfile", tag: str | None = None) -> str:
        """Build and return an immutable environment image identifier from context_dir."""


@runtime_checkable
class CapacityProbeCapable(Protocol):
    """Optional capability for backends reporting real-time capacity and concurrency headroom."""

    async def probe_capacity(self) -> BackendCapacity:
        """Sample live backend capacity, active execution count, and queue depth."""


@runtime_checkable
class StdioCapable(Protocol):
    """Optional capability for backends supporting interactive bidirectional stdio pipes."""

    async def open_stdio(
        self,
        handle_id: str,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> StdioStream:
        """Launch a command inside handle_id and return a live NDJSON StdioStream."""


def cpu_quota_env(cpu_quota_cores: int) -> dict[str, str]:
    """Align build/runtime concurrency env vars with the assigned CPU quota to prevent false OOM."""
    if type(cpu_quota_cores) is not int or cpu_quota_cores < 1:
        raise ValueError(f"cpu_quota_cores must be a positive integer, got {cpu_quota_cores!r}")
    cores = str(cpu_quota_cores)
    return {
        "GOMAXPROCS": cores,
        "MAKEFLAGS": f"-j{cores}",
        "CMAKE_BUILD_PARALLEL_LEVEL": cores,
        "RAYON_NUM_THREADS": cores,
        "OMP_NUM_THREADS": cores,
        "UV_CONCURRENCY": cores,
        "OPENBLAS_NUM_THREADS": cores,
        "MKL_NUM_THREADS": cores,
    }
