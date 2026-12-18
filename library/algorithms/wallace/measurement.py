# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Episode counting, gap rule verdicts, and adaptive power-of-two triage."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from fractions import Fraction


@dataclass(frozen=True, slots=True)
class Tally:
    """Pooled binary observations for one (candidate, task) pair."""

    measured: int = 0
    passes: int = 0
    inconclusive: int = 0

    def __post_init__(self) -> None:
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
    """Gap rule and triage thresholds (upstream ``ingredient/task_eval.py``)."""

    task_episodes: int = 4
    gain_gap: int = 2
    pass_threshold: int = 3
    triage_tolerance: float = 0.25
    rerun_limit: int | None = None

    def __post_init__(self) -> None:
        if self.task_episodes < 1:
            raise ValueError("task_episodes must be at least 1")
        if not 1 <= self.gain_gap <= self.task_episodes:
            raise ValueError("gain_gap must be between one and task_episodes")
        if not 1 <= self.pass_threshold <= self.task_episodes:
            raise ValueError("pass_threshold must be between one and task_episodes")
        if not (math.isfinite(self.triage_tolerance) and 0 <= self.triage_tolerance <= 1):
            raise ValueError("triage_tolerance must be between zero and one")
        if self.rerun_limit is not None and self.rerun_limit < 0:
            raise ValueError("rerun_limit must be nonnegative")

    def pass_floor(self, episodes: int) -> int:
        return math.ceil(episodes * self.pass_threshold / self.task_episodes)

    def passed(self, tally: Tally) -> bool:
        return tally.measured > 0 and tally.passes >= self.pass_floor(tally.measured)

    def can_gain(self, tally: Tally) -> bool:
        return tally.passes <= self.task_episodes - self.gain_gap

    def verdict(self, base: Tally, candidate: Tally) -> str:
        if base.measured == 0 or candidate.measured == 0:
            return "equal"
        gap = candidate.passes - base.passes
        if gap >= self.gain_gap:
            return "gained"
        if gap <= -self.gain_gap:
            return "lost"
        return "equal"


@dataclass(frozen=True, slots=True)
class MeasurementStep:
    """Next scheduling decision for one (candidate, task) pair."""

    checkpoint: int
    request: int
    inherit: bool = False


def triage_keeps(parent: Tally, passes: int, checkpoint: int, rules: GapRules) -> bool:
    """Return True when candidate pass rate at checkpoint stays within tolerance of parent."""
    if parent.measured == 0:
        return False
    parent_rate = Fraction(parent.passes, parent.measured)
    tolerance = Fraction(rules.triage_tolerance).limit_denominator(10**6)
    return abs(Fraction(passes, checkpoint) - parent_rate) <= tolerance


def next_checkpoint(parent: Tally, passes: int, previous: int, rules: GapRules) -> int:
    """Next power-of-two checkpoint below task_episodes where inheriting parent remains reachable."""
    target = 1 << previous.bit_length()
    while target < rules.task_episodes:
        possible = range(passes, passes + target - previous + 1)
        if any(triage_keeps(parent, count, target, rules) for count in possible):
            return target
        target *= 2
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
    if not checkpoint:
        checkpoint = rules.task_episodes if parent is None else next_checkpoint(parent, 0, 0, rules)
    extra = rules.task_episodes if rules.rerun_limit is None else rules.rerun_limit
    spent = tally.measured + tally.inconclusive
    while True:
        missing = min(checkpoint - tally.measured, checkpoint + extra - spent)
        if missing > 0:
            return MeasurementStep(checkpoint, missing)
        if parent is None or checkpoint >= rules.task_episodes:
            return MeasurementStep(checkpoint, 0)
        if triage_keeps(parent, tally.passes, checkpoint, rules):
            return MeasurementStep(checkpoint, 0, inherit=True)
        checkpoint = next_checkpoint(parent, tally.passes, checkpoint, rules)
