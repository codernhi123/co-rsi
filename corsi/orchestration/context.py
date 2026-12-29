# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Separate algorithm configuration, operator bindings and runtime capabilities."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol


class RuntimePort(Protocol):
    """Minimal orthogonal runtime surface exposed to external orchestrators."""

    @property
    def run_id(self) -> str:
        ...

    @property
    def max_attempts(self) -> int:
        ...

    @property
    def run_seed(self) -> int:
        ...

    @property
    def state(self) -> Any:
        ...

    @property
    def budget(self) -> Any:
        ...

    @property
    def scope_spec(self) -> Any:
        ...

    def compute(
        self,
        key: str,
        operator: Any,
        *,
        request: Any,
        target_snapshot_id: str | None = None,
        slot: str | None = None,
        role: str | None = None,
        label: str | None = None,
        config_override: Mapping[str, Any] | None = None,
        resource_request: Any = None,
    ) -> Any:
        ...

    def submit_compute(
        self,
        key: str,
        operator: Any,
        *,
        request: Any,
        target_snapshot_id: str | None = None,
        slot: str | None = None,
        role: str | None = None,
        label: str | None = None,
        config_override: Mapping[str, Any] | None = None,
        resource_request: Any = None,
        settle_cancelled: bool = False,
    ) -> Any:
        ...

    def edit(
        self,
        key: str,
        base_snapshot: str,
        editor: Any,
        *,
        request: Any,
        origin_parent_id: str | None = None,
        scope_override: Any = None,
        slot: str = "optimize",
        label: str | None = None,
        config_override: Mapping[str, Any] | None = None,
    ) -> Any:
        ...

    def submit_edit(
        self,
        key: str,
        base_snapshot: str,
        editor: Any,
        *,
        request: Any,
        origin_parent_id: str | None = None,
        scope_override: Any = None,
        slot: str = "optimize",
        label: str | None = None,
        config_override: Mapping[str, Any] | None = None,
        settle_cancelled: bool = False,
    ) -> Any:
        ...

    def rollout(
        self,
        key: str,
        snapshot_id: str,
        *,
        plan: Any = None,
        task_ids: Any = None,
        task_pool: Any = None,
        repetitions: int | None = None,
        seed: int | None = None,
        temperature: float | None = None,
        grade: bool = True,
        capture_rl_tokens: bool = False,
        label: str | None = None,
        attempt: Any = None,
    ) -> Any:
        ...

    def evaluate(
        self,
        key: str,
        snapshot_id: str,
        split: str,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        ...

    def retain(
        self,
        key: str,
        snapshot_id: str,
        *,
        parents: Any,
        kind: str = "promoted",
        evidence_ids: Any = (),
        reason: str = "",
    ) -> Any:
        ...

    def map_ops(self, key: str, specs: Any, *, max_concurrency: int | None = None) -> Any:
        ...

    def wait_any(self, handles: Any) -> Any:
        ...

    def cancel(self, handle: Any) -> Any:
        ...

    def load_state(self, key: str) -> Any:
        ...

    def save_state(self, *, key: str, value: Any) -> Any:
        ...

    def finish(self, reason: str, versions: Any) -> Any:
        ...

    def finish_selected(
        self,
        reason: str,
        versions: Any,
        selected: str | None,
        *,
        selected_evaluation: Any = None,
        **fields: Any,
    ) -> Any:
        ...


@dataclass(frozen=True)
class OrchestrationContext:
    config: Mapping
    operators: object
    runtime: RuntimePort | Any
    root: str


def runtime_seed(runtime, config=None) -> int:
    """Return explicit config seed if set, otherwise runtime.run_seed."""
    if isinstance(config, Mapping) and "seed" in config and config["seed"] is not None:
        return int(config["seed"])
    raw = getattr(runtime, "run_seed", None)
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    cfg = getattr(runtime, "config", None)
    if isinstance(cfg, Mapping) and isinstance(cfg.get("run_seed"), int) and not isinstance(cfg.get("run_seed"), bool):
        return int(cfg["run_seed"])
    return 0


def runtime_max_attempts(runtime) -> int | None:
    """Return positive runtime.max_attempts cap if configured, else None."""
    raw = getattr(runtime, "max_attempts", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None
