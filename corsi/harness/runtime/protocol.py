# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified runtime provider contracts for ACP-backed harnesses."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from corsi.contracts.acp import SpawnSpec


@dataclass(frozen=True)
class RuntimeHandle:
    """Running or prepared harness runtime bound to an ACP SpawnSpec."""

    backend: str
    spawn_spec: SpawnSpec
    working_dir: Path
    gateway_url: str | None = None
    home_dir: Path | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


class RuntimeProvider(Protocol):
    """Lifecycle provider preparing a runnable ACP SpawnSpec and backing runtime."""

    async def start(
        self,
        *,
        working_dir: Path | None = None,
        home_dir: Path | None = None,
        model_env: Mapping[str, str] | None = None,
        candidate_dir: Path | None = None,
        candidate_binary: Path | None = None,
        adapter_command: Sequence[str] = (),
    ) -> RuntimeHandle:
        """Start or prepare the harness runtime and return its handle."""
        ...

    async def stop(self, handle: RuntimeHandle) -> None:
        """Release runtime processes and provider-owned temporary resources."""
        ...
