# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Plateau and branch-exhaustion tracking for Arbor search rounds."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from corsi.algorithm.arbor.idea_tree import IdeaNode, IdeaTree

EscalationLevel = Literal["warn", "paradigm_shift", "stop"]

_TIER_BANNERS: dict[EscalationLevel, tuple[str, str]] = {
    "warn": ("Warning", "CONVERGENCE WARNING"),
    "paradigm_shift": ("Alert", "CONVERGENCE: PARADIGM SHIFT REQUIRED"),
    "stop": ("Critical", "CONVERGENCE: STOP RECOMMENDED"),
}


@dataclass(frozen=True)
class ConvergenceConfig:
    """Thresholds controlling plateau detection and escalation."""

    enabled: bool = True
    min_experiments: int = 4
    window_size: int = 5
    improvement_threshold: float = 0.001
    parent_exhaustion_count: int = 3
    warn_after: int = 3
    force_after: int = 5
    stop_after: int = 8

    @classmethod
    def from_orchestrator_config(cls, config: dict) -> ConvergenceConfig:
        return cls(
            enabled=bool(config.get("convergence_enabled", True)),
            min_experiments=int(config.get("convergence_min_experiments", 4)),
            window_size=int(config.get("convergence_window_size", 5)),
            improvement_threshold=float(config.get("convergence_improvement_threshold", 0.001)),
            parent_exhaustion_count=int(config.get("convergence_parent_exhaustion_count", 3)),
            warn_after=int(config.get("convergence_warn_after", 3)),
            force_after=int(config.get("convergence_force_after", 5)),
            stop_after=int(config.get("convergence_stop_after", 8)),
        )


@dataclass(frozen=True)
class ConvergenceSignal:
    """Structured plateau diagnosis emitted to the Arbor coordinator."""

    level: EscalationLevel
    reason: str
    velocity: float
    consecutive_non_improving: int
    exhausted_parents: tuple[str, ...]
    suggested_actions: tuple[str, ...]


def _clears_gain_floor(tree: IdeaTree, score: float, reference: float, ratio: float) -> bool:
    if not tree.is_improvement(score, reference):
        return False
    floor = abs(reference) * ratio
    min_delta = floor if floor > 0.0 else ratio
    return tree.score_delta(score, reference) > min_delta


def _scored_history(tree: IdeaTree, order: list[str]) -> list[IdeaNode]:
    completed: list[IdeaNode] = []
    for item in tree.get_all_nodes():
        if item.id == tree.root_id or item.score is None:
            continue
        if item.status in ("done", "merged"):
            completed.append(item)
    if not order:
        completed.sort(key=lambda item: item.id)
        return completed
    rank_lookup = {nid: pos for pos, nid in enumerate(order)}
    fallback = len(order)
    completed.sort(key=lambda item: (rank_lookup.get(item.id, fallback), item.id))
    return completed


def _trailing_stall_streak(
    tree: IdeaTree,
    history: list[IdeaNode],
    reference: float,
    ratio: float,
) -> int:
    # A merged node defines the active trunk score (delta == 0 against itself),
    # so stop counting at the latest merge boundary to avoid charging pre-merge
    # trials against post-merge progress.
    streak = 0
    for item in reversed(history):
        if item.status == "merged":
            break
        if item.score is not None and _clears_gain_floor(tree, item.score, reference, ratio):
            break
        streak += 1
    return streak


def _escalation_tier(streak: int, cfg: ConvergenceConfig) -> EscalationLevel | None:
    if streak >= cfg.stop_after:
        return "stop"
    if streak >= cfg.force_after:
        return "paradigm_shift"
    if streak >= cfg.warn_after:
        return "warn"
    return None


def _recent_gain_rate(
    tree: IdeaTree,
    history: list[IdeaNode],
    reference: float,
    span: int,
) -> float:
    if len(history) < 2 or span <= 0:
        return 0.0
    tail = history[-span:]
    if not tail:
        return 0.0
    best_gain = 0.0
    for item in tail:
        if item.score is None:
            continue
        gain = tree.score_delta(item.score, reference)
        if gain > best_gain:
            best_gain = gain
    return best_gain / len(tail)


def _stalled_branch_ids(
    tree: IdeaTree,
    reference: float,
    cfg: ConvergenceConfig,
) -> tuple[str, ...]:
    limit = cfg.parent_exhaustion_count
    stalled: list[str] = []
    for parent in tree.get_all_nodes():
        if parent.id == tree.root_id or not parent.children_ids:
            continue
        finished_kids: list[IdeaNode] = []
        for child in tree.get_children(parent.id):
            if child.score is not None and child.status in ("done", "merged"):
                finished_kids.append(child)
        if len(finished_kids) < limit:
            continue
        tail_kids = finished_kids[-limit:]
        improved = False
        for child in tail_kids:
            if child.score is not None and _clears_gain_floor(
                tree, child.score, reference, cfg.improvement_threshold
            ):
                improved = True
                break
        if not improved:
            stalled.append(parent.id)
    return tuple(stalled)


def _guidance_for_tier(tier: EscalationLevel, stalled_parents: tuple[str, ...]) -> tuple[str, ...]:
    if tier == "warn":
        return (
            "Explore a qualitatively different mechanism family instead of small tweaks",
            "Synthesize complementary lessons across verified branches",
            "Re-evaluate whether the active strategy has reached diminishing returns",
        )
    if tier == "paradigm_shift":
        return (
            "REQUIRED: Propose a distinct mechanism family rather than refining the same branch",
            f"Stop expanding exhausted parent branches: {list(stalled_parents)}",
            "Start a new top-level direction targeting a separate failure mode",
            "Conclude the search if no credible orthogonal direction remains",
        )
    return (
        "Check whether combining previously successful mechanisms is still untested",
        "Stop exploration and retain the best validated trunk snapshot",
        "Continue past STOP only with a clearly orthogonal mechanism and explicit rationale",
    )


class ConvergenceDetector:
    """Monitors hypothesis-tree progress and emits plateau interventions."""

    def __init__(
        self,
        tree: IdeaTree,
        config: ConvergenceConfig,
        *,
        completion_order: list[str] | None = None,
    ) -> None:
        self._tree = tree
        self._config = config
        self._order: list[str] = list(completion_order or ())

    @property
    def completion_order(self) -> list[str]:
        return list(self._order)

    def on_experiment_complete(self, node_id: str) -> ConvergenceSignal | None:
        if node_id not in self._order:
            self._order.append(node_id)
        return self.evaluate()

    def evaluate(self) -> ConvergenceSignal | None:
        cfg = self._config
        if not cfg.enabled:
            return None
        trunk = self._tree.meta.get("trunk_score")
        if trunk is None:
            return None

        history = _scored_history(self._tree, self._order)
        if len(history) < cfg.min_experiments:
            return None

        streak = _trailing_stall_streak(self._tree, history, trunk, cfg.improvement_threshold)
        tier = _escalation_tier(streak, cfg)
        if tier is None:
            return None

        rate = _recent_gain_rate(self._tree, history, trunk, cfg.window_size)
        stalled = _stalled_branch_ids(self._tree, trunk, cfg)
        direction = self._tree.meta.get("metric_direction", "maximize")
        sense = "higher is better" if direction == "maximize" else "lower is better"
        summary = (
            f"No meaningful trunk gain over the last {streak} completed experiments "
            f"(trunk={trunk:.5f}, {sense}; recent gain rate={rate:.6f}/exp)."
        )
        return ConvergenceSignal(
            level=tier,
            reason=summary,
            velocity=rate,
            consecutive_non_improving=streak,
            exhausted_parents=stalled,
            suggested_actions=_guidance_for_tier(tier, stalled),
        )

    @staticmethod
    def format_intervention(signal: ConvergenceSignal) -> str:
        severity, title = _TIER_BANNERS.get(signal.level, ("Critical", "CONVERGENCE: STOP RECOMMENDED"))
        blocks = [f"## [{severity}] {title}", "", signal.reason]
        if signal.exhausted_parents:
            blocks.extend(
                [
                    "",
                    f"**Exhausted parent branches** (avoid further expansion): {list(signal.exhausted_parents)}",
                ]
            )
        action_lines = ["", "**Recommended next steps:**"]
        for index, step in enumerate(signal.suggested_actions, 1):
            action_lines.append(f"{index}. {step}")
        blocks.extend(action_lines)
        if signal.level == "stop":
            blocks.extend(
                [
                    "",
                    "You may override this recommendation ONLY when proposing an orthogonal "
                    "mechanism that directly addresses why prior branches plateaued, and you "
                    "must justify that expectation explicitly.",
                ]
            )
        return "\n".join(blocks)
