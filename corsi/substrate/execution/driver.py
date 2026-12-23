# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified ExecutionDriver SPI and ExecutionHandle contract.

Subprocess environment sanitization is owned exclusively by
``corsi.substrate.storage.policy_guard.ExecEnvPolicy``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

DriverType = Literal["local_process", "sandbox", "remote_daemon", "detached_ssh"]


def inject_p2_reservation_env(spec: Mapping[str, object], env: dict[str, str]) -> dict[str, str]:
    """Attach reserved P2 checkpoint/attempt metadata env vars when provided in spec."""
    checkpoint_dir = spec.get("checkpoint_dir")
    if isinstance(checkpoint_dir, str) and checkpoint_dir.strip():
        env["CORSI_CHECKPOINT_DIR"] = checkpoint_dir
    attempt_num = spec.get("attempt")
    if attempt_num is not None:
        env["CORSI_ATTEMPT"] = str(attempt_num)
    return env


@dataclass(frozen=True)
class ExecutionHandle:
    """Immutable handle identifying one driver-managed physical execution."""

    execution_id: str
    driver_type: DriverType
    lease_generation: int
    remote_ref: str
    metadata: Mapping[str, str] = field(default_factory=dict)


class ExecutionDriver(Protocol):
    """Unified execution backend protocol shared by local, sandbox, daemon, and SSH drivers."""

    def launch(self, spec: Mapping[str, object]) -> ExecutionHandle:
        """Start an execution (or idempotently attach) and return its handle."""

    def poll(self, handle: ExecutionHandle) -> Mapping[str, object]:
        """Inspect current status without blocking on long-lived connections."""

    def is_alive(self, handle: ExecutionHandle) -> bool:
        """Return True if the managed execution is still running."""

    def drain(self, handle: ExecutionHandle, grace_sec: float) -> None:
        """Send graceful shutdown signal and wait up to grace_sec before escalation."""

    def force_kill(self, handle: ExecutionHandle) -> None:
        """Immediately terminate all owned processes/containers for this handle."""

    def fetch_artifacts(self, handle: ExecutionHandle, dest_dir: str) -> Mapping[str, object]:
        """Retrieve logs and declared output artifacts into dest_dir."""

    def verify_clean(self, handle: ExecutionHandle) -> bool:
        """Verify physical termination (process group empty / container absent) before lease release."""
