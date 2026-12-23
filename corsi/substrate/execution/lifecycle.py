# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Four-stage execution lifecycle state machine and dual-clock budget tracker."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

WaitReason = Literal[
    "frontier_full",
    "wave_dependency",
    "compute_quota",
    "model_rate_limit",
    "resource_lease_busy",
    "infeasible",
]


class ExecutionStage(StrEnum):
    """Four-stage execution lifecycle plus terminal states."""

    QUEUED = "Queued"
    ACQUIRING = "Acquiring"
    RUNNING = "Running"
    TEARDOWN = "Teardown"
    COMPLETED = "Completed"
    FAILED = "Failed"
    TIMED_OUT = "TimedOut"
    CANCELLED = "Cancelled"
    QUARANTINED = "Quarantined"


TERMINAL_STAGES: frozenset[ExecutionStage] = frozenset(
    {
        ExecutionStage.COMPLETED,
        ExecutionStage.FAILED,
        ExecutionStage.TIMED_OUT,
        ExecutionStage.CANCELLED,
        ExecutionStage.QUARANTINED,
    }
)


class RunningSubstate(StrEnum):
    """Sub-states inside Running separating active work from paused waits."""

    ACTIVE = "Active"
    SUSPENDED = "Suspended"


class TeardownSubstate(StrEnum):
    """Sub-states inside Teardown separating process drain from physical verification."""

    DRAINING = "Draining"
    VERIFYING_RELEASE = "VerifyingRelease"


_ALLOWED_TRANSITIONS: dict[ExecutionStage, frozenset[ExecutionStage]] = {
    ExecutionStage.QUEUED: frozenset(
        {
            ExecutionStage.ACQUIRING,
            ExecutionStage.FAILED,
            ExecutionStage.TIMED_OUT,
            ExecutionStage.CANCELLED,
        }
    ),
    ExecutionStage.ACQUIRING: frozenset({ExecutionStage.RUNNING, ExecutionStage.TEARDOWN}),
    ExecutionStage.RUNNING: frozenset({ExecutionStage.TEARDOWN}),
    ExecutionStage.TEARDOWN: frozenset(
        {
            ExecutionStage.COMPLETED,
            ExecutionStage.FAILED,
            ExecutionStage.TIMED_OUT,
            ExecutionStage.CANCELLED,
            ExecutionStage.QUARANTINED,
        }
    ),
    ExecutionStage.COMPLETED: frozenset(),
    ExecutionStage.FAILED: frozenset(),
    ExecutionStage.TIMED_OUT: frozenset(),
    ExecutionStage.CANCELLED: frozenset(),
    ExecutionStage.QUARANTINED: frozenset(),
}


def _require_positive_finite(value: float, name: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class ClockBudget:
    """Dual-clock and phase protection budget for one managed execution."""

    wall_timeout_sec: float
    working_timeout_sec: float | None = None
    acquire_timeout_sec: float = 120.0
    teardown_timeout_sec: float = 30.0

    def __post_init__(self) -> None:
        _require_positive_finite(self.wall_timeout_sec, "wall_timeout_sec")
        if self.working_timeout_sec is not None:
            _require_positive_finite(self.working_timeout_sec, "working_timeout_sec")
        _require_positive_finite(self.acquire_timeout_sec, "acquire_timeout_sec")
        _require_positive_finite(self.teardown_timeout_sec, "teardown_timeout_sec")


class DualClock:
    """Tracks wall-clock latency alongside pausable working execution time."""

    def __init__(self, budget: ClockBudget, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.budget = budget
        self._clock = clock
        now = float(clock())
        self.wall_started_at = now
        self.stage = ExecutionStage.QUEUED
        self.running_substate: RunningSubstate | None = None
        self._active_started_at: float | None = None
        self._working_accumulated_sec = 0.0
        self.acquire_started_at: float | None = None
        self.teardown_started_at: float | None = None

    def _flush_active(self, now: float) -> None:
        if self._active_started_at is not None:
            self._working_accumulated_sec += max(0.0, now - self._active_started_at)
            self._active_started_at = None

    def on_stage_enter(
        self,
        stage: ExecutionStage,
        *,
        running_substate: RunningSubstate | None = None,
    ) -> None:
        now = float(self._clock())
        self._flush_active(now)
        self.stage = stage
        if stage == ExecutionStage.ACQUIRING:
            self.acquire_started_at = now
            self.running_substate = None
            return
        if stage == ExecutionStage.RUNNING:
            substate = running_substate or RunningSubstate.ACTIVE
            self.running_substate = substate
            if substate == RunningSubstate.ACTIVE:
                self._active_started_at = now
            return
        if stage == ExecutionStage.TEARDOWN:
            self.teardown_started_at = now
            self.running_substate = None
            return
        self.running_substate = None

    def suspend(self) -> None:
        """Pause working_limit while remaining inside Running (e.g. 429 backoff or waiting_child)."""
        if self.stage != ExecutionStage.RUNNING:
            raise ValueError(f"Cannot suspend execution outside Running stage: {self.stage.value}")
        now = float(self._clock())
        self._flush_active(now)
        self.running_substate = RunningSubstate.SUSPENDED

    def resume(self) -> None:
        """Resume working_limit inside Running after wait or backoff ends."""
        if self.stage != ExecutionStage.RUNNING:
            raise ValueError(f"Cannot resume execution outside Running stage: {self.stage.value}")
        if self.running_substate != RunningSubstate.ACTIVE:
            self.running_substate = RunningSubstate.ACTIVE
            self._active_started_at = float(self._clock())

    @property
    def wall_elapsed(self) -> float:
        return max(0.0, float(self._clock()) - self.wall_started_at)

    @property
    def working_elapsed(self) -> float:
        if self._active_started_at is None:
            return self._working_accumulated_sec
        return self._working_accumulated_sec + max(0.0, float(self._clock()) - self._active_started_at)

    @property
    def acquire_elapsed(self) -> float:
        if self.stage != ExecutionStage.ACQUIRING or self.acquire_started_at is None:
            return 0.0
        return max(0.0, float(self._clock()) - self.acquire_started_at)

    @property
    def teardown_elapsed(self) -> float:
        if self.stage != ExecutionStage.TEARDOWN or self.teardown_started_at is None:
            return 0.0
        return max(0.0, float(self._clock()) - self.teardown_started_at)

    @property
    def remaining_wall(self) -> float:
        return max(0.0, self.budget.wall_timeout_sec - self.wall_elapsed)

    @property
    def remaining_working(self) -> float | None:
        if self.budget.working_timeout_sec is None:
            return None
        return max(0.0, self.budget.working_timeout_sec - self.working_elapsed)

    def check_timeout(self) -> Literal["wall_deadline", "working_limit", "acquire_timeout", "teardown_timeout"] | None:
        if self.stage in TERMINAL_STAGES:
            return None
        if self.stage == ExecutionStage.TEARDOWN:
            if self.teardown_elapsed >= self.budget.teardown_timeout_sec:
                return "teardown_timeout"
            return None
        if self.wall_elapsed >= self.budget.wall_timeout_sec:
            return "wall_deadline"
        if self.stage == ExecutionStage.ACQUIRING and self.acquire_elapsed >= self.budget.acquire_timeout_sec:
            return "acquire_timeout"
        if (
            self.stage == ExecutionStage.RUNNING
            and self.running_substate == RunningSubstate.ACTIVE
            and self.budget.working_timeout_sec is not None
        ):
            if self.working_elapsed >= self.budget.working_timeout_sec:
                return "working_limit"
        return None


@dataclass
class ExecutionLifecycle:
    """Full 4-stage lifecycle state machine paired with DualClock and wait attribution."""

    execution_id: str
    budget: ClockBudget
    clock_fn: Callable[[], float] = time.monotonic
    stage: ExecutionStage = ExecutionStage.QUEUED
    running_substate: RunningSubstate | None = None
    teardown_substate: TeardownSubstate | None = None
    wait_reason: WaitReason | None = None
    timestamps: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.clock = DualClock(self.budget, clock=self.clock_fn)
        self.timestamps["queued_at"] = self.clock.wall_started_at

    def set_wait_reason(self, reason: WaitReason | None) -> None:
        self.wait_reason = reason

    def transition_to(
        self,
        next_stage: ExecutionStage,
        *,
        running_substate: RunningSubstate | None = None,
        teardown_substate: TeardownSubstate | None = None,
        wait_reason: WaitReason | None = None,
    ) -> None:
        allowed = _ALLOWED_TRANSITIONS[self.stage]
        if next_stage not in allowed:
            raise ValueError(f"Illegal ExecutionStage transition: {self.stage.value} -> {next_stage.value}")
        self.stage = next_stage
        self.wait_reason = wait_reason
        if next_stage == ExecutionStage.RUNNING:
            self.running_substate = running_substate or RunningSubstate.ACTIVE
            self.teardown_substate = None
            self.timestamps.setdefault("running_at", float(self.clock_fn()))
        elif next_stage == ExecutionStage.TEARDOWN:
            self.running_substate = None
            self.teardown_substate = teardown_substate or TeardownSubstate.DRAINING
            self.timestamps.setdefault("teardown_at", float(self.clock_fn()))
        elif next_stage == ExecutionStage.ACQUIRING:
            self.running_substate = None
            self.teardown_substate = None
            self.timestamps.setdefault("acquiring_at", float(self.clock_fn()))
        else:
            self.running_substate = None
            self.teardown_substate = None
            self.timestamps.setdefault("finished_at", float(self.clock_fn()))
        self.clock.on_stage_enter(next_stage, running_substate=self.running_substate)

    def enter_verifying_release(self) -> None:
        if self.stage != ExecutionStage.TEARDOWN:
            raise ValueError(f"VerifyingRelease requires Teardown stage, got {self.stage.value}")
        self.teardown_substate = TeardownSubstate.VERIFYING_RELEASE

    def suspend(self, reason: WaitReason | None = None) -> None:
        self.clock.suspend()
        self.running_substate = RunningSubstate.SUSPENDED
        self.wait_reason = reason

    def resume(self) -> None:
        self.clock.resume()
        self.running_substate = RunningSubstate.ACTIVE
        self.wait_reason = None
