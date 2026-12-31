# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Episode counting, strictness-derived gap rule verdicts, and fractional halving triage."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from corsi.contracts.evaluation import scored_task_execution_failure


def is_settled_failure_item(conditions: Mapping[str, Any] | None, item: Mapping[str, Any]) -> bool:
    """Return True only when a ``score_source='failure'`` item is formally settled as a task failure."""
    if item.get("score_source") != "failure":
        return False
    cond = conditions if isinstance(conditions, Mapping) else {}
    return scored_task_execution_failure(cond, item) or (
        item.get("status") == "error"
        and bool(cond.get("require_all_attempted"))
        and item.get("failed_stage") != "grade"
    )


@dataclass(frozen=True, slots=True)
class Tally:
    """Pooled binary observations for one (candidate, task) pair."""

    measured: int = 0
    passes: int = 0
    inconclusive: int = 0

    def __post_init__(self) -> None:
        if any(type(v) is not int for v in (self.measured, self.passes, self.inconclusive)):
            raise ValueError("Invalid Wallace RSI episode counts")
        if not 0 <= self.passes <= self.measured or self.inconclusive < 0:
            raise ValueError("Invalid Wallace RSI episode counts")

    @classmethod
    def from_verdicts(cls, verdicts: Iterable[bool | None]) -> Tally:
        passes = 0
        failures = 0
        inconclusive = 0
        for verdict in verdicts:
            if verdict is None:
                inconclusive += 1
            elif verdict is True:
                passes += 1
            elif verdict is False:
                failures += 1
            else:
                raise ValueError("Wallace RSI needs a pass, fail or inconclusive verdict")
        return cls(passes + failures, passes, inconclusive)

    @property
    def rate(self) -> float:
        return self.passes / self.measured if self.measured else 0.0


@dataclass(frozen=True, slots=True)
class GapRules:
    """Gap rule and triage thresholds aligned with upstream ``ingredient/task_eval.py`` (``7fc5e77b``)."""

    task_episodes: int = 4
    strictness: float = 0.8
    first_checkpoint: float = 0.25
    triage_tolerance: float = 0.5
    rerun_limit: int | None = None

    def __post_init__(self) -> None:
        if type(self.task_episodes) is not int or self.task_episodes < 1:
            raise ValueError("task_episodes must be an integer >= 1")
        if (
            isinstance(self.strictness, bool)
            or not isinstance(self.strictness, (int, float))
            or not (math.isfinite(self.strictness) and self.strictness > 0)
        ):
            raise ValueError("strictness must be finite and positive")
        if (
            isinstance(self.first_checkpoint, bool)
            or not isinstance(self.first_checkpoint, (int, float))
            or not (math.isfinite(self.first_checkpoint) and 0 < self.first_checkpoint <= 1)
        ):
            raise ValueError("first_checkpoint must be in (0, 1]")
        if (
            isinstance(self.triage_tolerance, bool)
            or not isinstance(self.triage_tolerance, (int, float))
            or not (math.isfinite(self.triage_tolerance) and self.triage_tolerance >= 0)
        ):
            raise ValueError("triage_tolerance must be finite and nonnegative")
        if self.rerun_limit is not None and (type(self.rerun_limit) is not int or self.rerun_limit < 0):
            raise ValueError("rerun_limit must be a nonnegative integer")

    def gap_of(self, episodes: int) -> int:
        if episodes < 1:
            raise ValueError("episodes must be at least 1")
        raw = self.strictness * math.sqrt(episodes) - 0.5 - 1e-12
        if not math.isfinite(raw) or raw >= episodes:
            return episodes
        return max(1, math.ceil(raw))

    @property
    def gain_gap(self) -> int:
        return self.gap_of(self.task_episodes)

    @property
    def pass_threshold(self) -> int:
        return self.task_episodes - self.gain_gap + 1

    def passed(self, tally: Tally) -> bool:
        return tally.measured > 0 and self.verdict(Tally(self.task_episodes, self.task_episodes), tally) != "lost"

    def can_gain(self, tally: Tally) -> bool:
        return not self.passed(tally)

    def verdict(self, base: Tally, candidate: Tally) -> str:
        base = base if base.measured > 0 else Tally(self.task_episodes, 0)
        candidate = candidate if candidate.measured > 0 else Tally(self.task_episodes, 0)
        if base.measured == candidate.measured:
            threshold = self.gap_of(base.measured)
            gap = candidate.passes - base.passes
            if gap >= threshold:
                return "gained"
            if gap <= -threshold:
                return "lost"
            return "equal"
        diff = candidate.rate - base.rate
        if abs(diff) <= 1e-12:
            return "equal"
        n_eff = 2.0 * base.measured * candidate.measured / (base.measured + candidate.measured)
        threshold_rate = min(1.0, (self.strictness * math.sqrt(n_eff) - 0.5) / n_eff)
        if diff > 1e-12 and diff >= threshold_rate - 1e-12:
            return "gained"
        if diff < -1e-12 and diff <= -threshold_rate + 1e-12:
            return "lost"
        return "equal"


@dataclass(frozen=True, slots=True)
class MeasurementStep:
    """Next scheduling decision for one (candidate, task) pair."""

    checkpoint: int
    request: int
    inherit: bool = False


def triage_checkpoints(rules: GapRules) -> tuple[int, ...]:
    """Fractional halving ladder testing unrounded share ``1 / 2**k >= first_checkpoint`` before ceiling."""
    episodes = rules.task_episodes
    points = {episodes}
    divisor = 2
    while episodes / divisor >= rules.first_checkpoint * episodes - 1e-12:
        points.add(max(1, math.ceil(episodes / divisor - 1e-12)))
        divisor *= 2
    return tuple(sorted(points))


def triage_keeps(parent: Tally, passes: int, checkpoint: int, rules: GapRules) -> bool:
    """Return True when candidate pass rate stays within ``t * sqrt((1/n + 1/n_B) / 2)`` of parent."""
    if checkpoint <= 0 or parent.measured <= 0:
        return False
    tolerance = rules.triage_tolerance * math.sqrt((1.0 / checkpoint + 1.0 / parent.measured) / 2.0)
    return abs((passes / checkpoint) - parent.rate) <= tolerance + 1e-12


def next_checkpoint(
    parent: Tally,
    passes: int,
    previous: int,
    rules: GapRules,
    *,
    measured: int | None = None,
    spent: int | None = None,
    extra: int | None = None,
) -> int:
    """Next fractional checkpoint below task_episodes where inheriting parent remains reachable."""
    base_measured = previous if measured is None else measured
    for target in triage_checkpoints(rules):
        if target <= previous or target >= rules.task_episodes:
            continue
        if spent is not None and extra is not None:
            addable = min(target - base_measured, target + extra - spent)
            if addable <= 0:
                continue
            final_n = base_measured + addable
        else:
            addable = target - base_measured
            if addable < 0:
                continue
            final_n = target
        possible = range(passes, passes + addable + 1)
        if any(triage_keeps(parent, count, final_n, rules) for count in possible):
            return target
    return rules.task_episodes


def measurement_step(
    rules: GapRules,
    observed: Tally | None = None,
    *,
    parent: Tally | None = None,
    checkpoint: int = 0,
) -> MeasurementStep:
    """Compute the next episode batch or inherit decision for one task."""
    tally = Tally() if observed is None else observed
    extra = rules.task_episodes if rules.rerun_limit is None else rules.rerun_limit
    spent = tally.measured + tally.inconclusive
    if not checkpoint:
        checkpoint = (
            rules.task_episodes
            if parent is None
            else next_checkpoint(parent, 0, 0, rules, measured=0, spent=0, extra=extra)
        )
    while True:
        missing = min(checkpoint - tally.measured, checkpoint + extra - spent)
        if missing > 0:
            return MeasurementStep(checkpoint, missing)
        if parent is None or checkpoint >= rules.task_episodes:
            return MeasurementStep(checkpoint, 0)
        if tally.measured > 0 and triage_keeps(parent, tally.passes, tally.measured, rules):
            return MeasurementStep(checkpoint, 0, inherit=True)
        checkpoint = next_checkpoint(
            parent,
            tally.passes,
            checkpoint,
            rules,
            measured=tally.measured,
            spent=spent,
            extra=extra,
        )
