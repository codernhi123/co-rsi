# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Wallace RSI search tree: frozen counts, WRS draws, climb-up placement, and Blank-root gate."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from random import Random
from types import MappingProxyType

from .measurement import GapRules, Tally
from .sampling import NodeStanding, SamplingRules, priorities, sample_focus

BLANK_ROOT = "blank-root"
SEED = "seed"
_STATE_VERSION = 1


@dataclass(frozen=True, slots=True)
class Observation:
    """Pooled verdicts and backing evaluation IDs for one (node, task)."""

    tally: Tally = Tally()
    evaluation_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "evaluation_ids", tuple(self.evaluation_ids))

    def to_state(self) -> dict:
        return dict(tally=asdict(self.tally), evaluation_ids=list(self.evaluation_ids))

    @classmethod
    def from_state(cls, state: dict) -> Observation:
        return cls(Tally(**state.get("tally", {})), tuple(state.get("evaluation_ids", ())))


@dataclass(frozen=True, slots=True)
class TaskEvidence:
    """Observed vs. effective (post-triage) counts for one task on one node."""

    observed: Observation
    effective: Observation
    count_source: str


@dataclass(frozen=True, slots=True)
class Node:
    """One frozen harness node in the Wallace RSI tree."""

    node_id: str
    snapshot_id: str
    derived_from: str
    placed_under: str
    derived_depth: int
    evidence: Mapping[str, TaskEvidence]
    passed_tasks: tuple[str, ...]
    dead: bool = False
    placed: int = 0


@dataclass(frozen=True, slots=True)
class Draw:
    """One open WRS draw: derived-from node and focus tasks."""

    number: int
    derived_from: str
    focus_tasks: tuple[str, ...]
    priority: float

    @property
    def candidate_id(self) -> str:
        return f"attempt-{self.number:08d}"


@dataclass(frozen=True, slots=True)
class PlacementRules:
    """Climb-up and Blank-root gate settings."""

    require_gain: bool = False
    blank_root_net_passes: int = 2
    blank_root_loss_budget: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.require_gain, bool):
            raise ValueError("require_gain must be a boolean")
        if type(self.blank_root_net_passes) is not int:
            raise ValueError("blank_root_net_passes must be an integer")
        if self.blank_root_loss_budget is not None and (
            type(self.blank_root_loss_budget) is not int or self.blank_root_loss_budget < 0
        ):
            raise ValueError("Blank-root loss budget must be a nonnegative integer")

    def prompt_summary(self, gap: GapRules) -> dict:
        """Numbers rendered into proposer/researcher [THE SEARCH] prompts."""
        return dict(
            task_episodes=gap.task_episodes,
            pass_threshold=gap.pass_threshold,
            gain_gap=gap.gain_gap,
            require_gain=self.require_gain,
            net_passes=self.blank_root_net_passes,
            loss_budget=self.blank_root_loss_budget,
        )


@dataclass(frozen=True, slots=True)
class Comparison:
    """Gap-rule verdict comparing one candidate against one ancestor."""

    node_id: str
    gains: tuple[str, ...]
    losses: tuple[str, ...]
    equal: tuple[str, ...] = ()

    @property
    def regresses(self) -> bool:
        return bool(self.losses)

    def improves(self, *, require_gain: bool) -> bool:
        if self.regresses:
            return False
        return bool(self.gains) or not require_gain


@dataclass(frozen=True, slots=True)
class Placement:
    """Outcome of placing one measured candidate into the tree."""

    node: Node
    diff_base: str
    reason: str
    climbed: bool
    comparisons: tuple[Comparison, ...]
    blank_root_gate: dict | None = None


class SearchTree:
    """Coordinator-owned Wallace RSI search tree with frozen node counts."""

    def __init__(
        self,
        task_ids: Iterable[str],
        *,
        gap: GapRules | None = None,
        sampling: SamplingRules | None = None,
        placement: PlacementRules | None = None,
    ) -> None:
        self.task_ids = tuple(sorted(set(task_ids)))
        self.gap = GapRules() if gap is None else gap
        self.sampling = SamplingRules() if sampling is None else sampling
        self.placement = PlacementRules() if placement is None else placement
        self._nodes: dict[str, Node] = {}
        self._open: dict[int, Draw] = {}
        self._picks: Counter[tuple[str, str]] = Counter()
        self._draws = 0
        self._placed_counter = 0

    def node(self, node_id: str) -> Node | None:
        return self._nodes.get(node_id)

    @property
    def nodes(self) -> tuple[Node, ...]:
        return tuple(self._nodes.values())

    @property
    def live_nodes(self) -> tuple[Node, ...]:
        return tuple(node for node in self._nodes.values() if not node.dead)

    @property
    def open_draws(self) -> tuple[Draw, ...]:
        return tuple(self._open.values())

    def live_leaves(self) -> tuple[Node, ...]:
        parents = {node.placed_under for node in self._nodes.values() if not node.dead}
        leaves = [node for node in self._nodes.values() if not node.dead and node.node_id not in parents]
        return tuple(sorted(leaves, key=lambda item: item.node_id))

    def plant_seed(self, snapshot_id: str, observations: Mapping[str, Observation]) -> Node:
        """Attach the measured seed directly under blank-root."""
        if SEED in self._nodes:
            return self._nodes.get(SEED)
        evidence = {}
        passed = []
        for task in self.task_ids:
            obs = observations.get(task, Observation())
            evidence[task] = TaskEvidence(observed=obs, effective=obs, count_source=SEED)
            if self.gap.passed(obs.tally):
                passed.append(task)
        seed = Node(
            node_id=SEED,
            snapshot_id=snapshot_id,
            derived_from=BLANK_ROOT,
            placed_under=BLANK_ROOT,
            derived_depth=1,
            evidence=MappingProxyType(evidence),
            passed_tasks=tuple(passed),
            dead=False,
            placed=0,
        )
        self._nodes[SEED] = seed
        return seed

    def _pass_rate(self, node: Node) -> float:
        if not self.task_ids:
            return 0.0
        total = 0.0
        for task in self.task_ids:
            item = node.evidence.get(task)
            if item is not None:
                total += item.effective.tally.rate
        return total / len(self.task_ids)

    def _seed_pass_rate(self) -> float:
        if not self.task_ids:
            return 1.0
        seed = self._nodes.get(SEED)
        floor = 1.0 / (self.gap.task_episodes * len(self.task_ids))
        return max(self._pass_rate(seed) if seed is not None else 0.0, floor)

    @staticmethod
    def _climbed(node: Node) -> bool:
        return node.derived_from != BLANK_ROOT and node.placed_under != node.derived_from

    def failed_tasks(self, node: Node) -> tuple[str, ...]:
        failed = []
        for task in self.task_ids:
            item = node.evidence.get(task)
            tally = item.effective.tally if item is not None else Tally()
            if self.gap.can_gain(tally):
                failed.append(task)
        return tuple(failed)

    @property
    def next_draw_number(self) -> int:
        return self._draws + 1

    def standings(self) -> tuple[list[NodeStanding], float, list[Node]]:
        """Compute WRS standings, seed pass rate, and live nodes without computing WRS weights."""
        live = self.live_nodes
        if not live:
            return [], self._seed_pass_rate(), []
        holders: Counter[str] = Counter()
        for node in live:
            for task in node.passed_tasks:
                holders[task] += 1
        live_children: Counter[str] = Counter()
        failed_draws: Counter[str] = Counter()
        for node in self._nodes.values():
            if not node.dead and node.placed_under in self._nodes:
                live_children[node.placed_under] += 1
            if node.derived_from in self._nodes and (node.dead or self._climbed(node)):
                failed_draws[node.derived_from] += 1
        in_progress: Counter[str] = Counter()
        for open_draw in self._open.values():
            in_progress[open_draw.derived_from] += 1
        seed_rate = self._seed_pass_rate()
        task_count = max(len(self.task_ids), 1)
        standings = []
        for node in live:
            unique = sum(1.0 / holders[task] for task in node.passed_tasks) / task_count
            standings.append(
                NodeStanding(
                    node_id=node.node_id,
                    pass_rate=seed_rate if node.node_id == SEED else self._pass_rate(node),
                    unique=unique,
                    climbed=self._climbed(node),
                    live_children=live_children[node.node_id],
                    in_progress=in_progress[node.node_id],
                    derived_depth=node.derived_depth,
                    failed_draws=failed_draws[node.node_id],
                )
            )
        return standings, seed_rate, sorted(live, key=lambda item: item.node_id)

    def standings_and_weights(self) -> tuple[list[NodeStanding], float, dict[str, float], list[Node]]:
        """Compute WRS standings, seed pass rate, weights, and drawable nodes in deterministic node-id order."""
        standings, seed_rate, live_sorted = self.standings()
        if not live_sorted:
            return [], seed_rate, {}, []
        weights = priorities(standings, seed_pass_rate=seed_rate, rules=self.sampling)
        drawable = [node for node in live_sorted if weights.get(node.node_id, 0.0) > 0.0 and self.failed_tasks(node)]
        return standings, seed_rate, weights, drawable

    def priorities(self) -> dict[str, float]:
        _, _, weights, _ = self.standings_and_weights()
        return weights

    def record_draw(self, derived_from: str, *, draw_number: int, priority: float) -> Draw:
        """Record a selected parent draw and sample focus tasks using a derived focus RNG."""
        chosen = self._nodes[derived_from]
        failed = self.failed_tasks(chosen)
        node_picks = {task: self._picks[(chosen.node_id, task)] for task in failed}
        focus_rng = Random(f"{self.sampling.random_seed}:{draw_number}:focus")
        focus = sample_focus(failed, node_picks, self.sampling, focus_rng)
        self._draws = draw_number
        for task in focus:
            self._picks[(chosen.node_id, task)] += 1
        result = Draw(
            number=draw_number,
            derived_from=chosen.node_id,
            focus_tasks=focus,
            priority=priority,
        )
        self._open[draw_number] = result
        return result

    def draw(self) -> Draw | None:
        """Draw one derived-from node and focus tasks using WRS; returns None when none drawable."""
        _, _, weights, drawable = self.standings_and_weights()
        if not drawable:
            return None
        draw_number = self._draws + 1
        rng = Random(f"{self.sampling.random_seed}:{draw_number}")
        node_weights = [weights.get(node.node_id, 0.0) for node in drawable]
        chosen = rng.choices(drawable, weights=node_weights, k=1)[0]
        return self.record_draw(chosen.node_id, draw_number=draw_number, priority=weights.get(chosen.node_id, 0.0))

    def discard(self, draw_number: int) -> None:
        """Resolve an open draw that produced no placeable candidate."""
        self._open.pop(draw_number, None)

    def _compare(self, candidate: Mapping[str, TaskEvidence], ancestor: Node) -> Comparison:
        gains = []
        losses = []
        equal = []
        for task in self.task_ids:
            base_item = ancestor.evidence.get(task)
            cand_item = candidate.get(task)
            base_tally = base_item.effective.tally if base_item is not None else Tally()
            cand_tally = cand_item.effective.tally if cand_item is not None else Tally()
            verdict = self.gap.verdict(base_tally, cand_tally)
            if verdict == "gained":
                gains.append(task)
            elif verdict == "lost":
                losses.append(task)
            else:
                equal.append(task)
        return Comparison(
            node_id=ancestor.node_id,
            gains=tuple(gains),
            losses=tuple(losses),
            equal=tuple(equal),
        )

    def _path_to_root(self, node_id: str) -> list[Node]:
        path = []
        cursor = node_id
        seen = set()
        while cursor and cursor != BLANK_ROOT and cursor not in seen:
            node = self._nodes.get(cursor)
            if node is None:
                break
            seen.add(cursor)
            path.append(node)
            cursor = node.placed_under
        return path

    def place(
        self,
        draw_number: int,
        node_id: str,
        snapshot_id: str,
        observations: Mapping[str, Observation],
        *,
        inherited: Iterable[str] = (),
    ) -> Placement:
        """Freeze candidate counts, walk up from derived-from, apply Blank-root gate, and attach."""
        if node_id in self._nodes:
            raise ValueError(f"Duplicate Wallace node_id: {node_id}")
        open_draw = self._open.pop(draw_number, None)
        if open_draw is None:
            raise KeyError(f"Unknown open draw: {draw_number}")
        derived = self._nodes.get(open_draw.derived_from)
        if derived is None:
            raise KeyError(f"Unknown derived-from node: {open_draw.derived_from}")
        inherited_set = set(inherited)
        evidence = {}
        passed = []
        for task in self.task_ids:
            obs = observations.get(task, Observation())
            parent_ev = derived.evidence.get(task) if task in inherited_set else None
            if parent_ev is not None and parent_ev.effective.tally.measured > 0:
                effective = parent_ev.effective
                source = parent_ev.count_source
            else:
                effective = obs
                source = node_id
            evidence[task] = TaskEvidence(observed=obs, effective=effective, count_source=source)
            if self.gap.passed(effective.tally):
                passed.append(task)
        passed_tuple = tuple(passed)
        measured = any(ev.observed.tally.measured > 0 for ev in evidence.values())
        comparisons: list[Comparison] = []
        against_derived: Comparison | None = None
        target: Node | None = None
        climbed = False
        for depth, ancestor in enumerate(self._path_to_root(derived.node_id)):
            comp = self._compare(evidence, ancestor)
            comparisons.append(comp)
            if depth == 0:
                against_derived = comp
            if measured and comp.improves(require_gain=self.placement.require_gain):
                target = ancestor
                climbed = depth > 0
                break
        self._placed_counter += 1
        if target is not None:
            gained = bool(comparisons[-1].gains)
            if target.node_id == derived.node_id:
                reason = "candidate_improved_derived_from_node" if gained else "candidate_matched_derived_from_node"
            else:
                reason = (
                    "candidate_climbed_to_lowest_improving_ancestor"
                    if gained
                    else "candidate_climbed_to_lowest_matched_ancestor"
                )
            node = Node(
                node_id=node_id,
                snapshot_id=snapshot_id,
                derived_from=derived.node_id,
                placed_under=target.node_id,
                derived_depth=derived.derived_depth + 1,
                evidence=MappingProxyType(evidence),
                passed_tasks=passed_tuple,
                dead=False,
                placed=self._placed_counter,
            )
            self._nodes[node_id] = node
            return Placement(
                node=node,
                diff_base=target.node_id,
                reason=reason,
                climbed=climbed,
                comparisons=tuple(comparisons),
            )
        if against_derived is None:
            against_derived = self._compare(evidence, derived)
        has_measured = any(ev.observed.tally.measured > 0 for ev in evidence.values())
        net = len(passed_tuple) - len(derived.passed_tasks)
        enough = net >= self.placement.blank_root_net_passes
        budget = self.placement.blank_root_loss_budget
        within_budget = budget is None or len(against_derived.losses) <= budget
        gate_passed = has_measured and enough and within_budget
        if gate_passed:
            gate_reason = "blank_root_gate_passed"
            reason = "candidate_started_new_lineage"
        elif not has_measured:
            gate_reason = "blank_root_gate_no_measured_episodes"
            reason = gate_reason
        elif not enough:
            gate_reason = "blank_root_gate_net_passes_below_threshold"
            reason = gate_reason
        else:
            gate_reason = "blank_root_gate_loss_budget_exceeded"
            reason = gate_reason
        gate = dict(
            passed=gate_passed,
            reason=gate_reason,
            pass_set_size=len(passed_tuple),
            derived_from_pass_set_size=len(derived.passed_tasks),
            net_passes=net,
            net_passes_needed=self.placement.blank_root_net_passes,
            gained_against_derived_from_node=list(against_derived.gains),
            lost_against_derived_from_node=list(against_derived.losses),
            loss_budget=budget,
        )
        node = Node(
            node_id=node_id,
            snapshot_id=snapshot_id,
            derived_from=derived.node_id,
            placed_under=BLANK_ROOT,
            derived_depth=derived.derived_depth + 1,
            evidence=MappingProxyType(evidence),
            passed_tasks=passed_tuple,
            dead=not gate_passed,
            placed=self._placed_counter,
        )
        self._nodes[node_id] = node
        return Placement(
            node=node,
            diff_base=derived.node_id,
            reason=reason,
            climbed=True,
            comparisons=tuple(comparisons),
            blank_root_gate=gate,
        )

    def to_state(self) -> dict:
        """Export tree state as plain JSON-serializable values in placement order."""
        nodes = []
        for node in self._nodes.values():
            observed = {task: ev.observed.to_state() for task, ev in node.evidence.items()}
            inherited = [task for task, ev in node.evidence.items() if ev.count_source != node.node_id]
            nodes.append(
                dict(
                    node_id=node.node_id,
                    snapshot_id=node.snapshot_id,
                    derived_from=node.derived_from,
                    placed_under=node.placed_under,
                    derived_depth=node.derived_depth,
                    dead=node.dead,
                    placed=node.placed,
                    observed=observed,
                    inherited=inherited,
                )
            )
        sampling = asdict(self.sampling)
        sampling["child_table"] = list(self.sampling.child_table)
        open_draws = []
        for draw in self._open.values():
            row = asdict(draw)
            row["focus_tasks"] = list(draw.focus_tasks)
            open_draws.append(row)
        return dict(
            version=_STATE_VERSION,
            task_ids=list(self.task_ids),
            gap=asdict(self.gap),
            sampling=sampling,
            placement=asdict(self.placement),
            nodes=nodes,
            draws=self._draws,
            placed_counter=self._placed_counter,
            open_draws=open_draws,
            focus_picks=[[nid, tid, count] for (nid, tid), count in sorted(self._picks.items())],
        )

    @classmethod
    def from_state(cls, state: dict) -> SearchTree:
        """Restore tree state without mutating open-draw reservations or picks."""
        if state.get("version") != _STATE_VERSION:
            raise ValueError("Unsupported Wallace RSI tree state version")
        tree = cls(
            state.get("task_ids", ()),
            gap=GapRules(**state.get("gap", {})),
            sampling=SamplingRules(**state.get("sampling", {})),
            placement=PlacementRules(**state.get("placement", {})),
        )
        for saved in state.get("nodes", ()):
            tree._restore_node(saved)
        tree._draws = int(state.get("draws", 0) or 0)
        tree._placed_counter = int(state.get("placed_counter", max(0, len(tree._nodes) - 1)) or 0)
        for saved_draw in state.get("open_draws", ()):
            draw = Draw(
                number=int(saved_draw.get("number")),
                derived_from=str(saved_draw.get("derived_from")),
                focus_tasks=tuple(saved_draw.get("focus_tasks", ())),
                priority=float(saved_draw.get("priority", 0.0)),
            )
            tree._open[draw.number] = draw
        for node_id, task_id, count in state.get("focus_picks", ()):
            if node_id not in tree._nodes or task_id not in tree.task_ids or count < 1:
                raise ValueError("Invalid Wallace RSI focus history")
            tree._picks[(node_id, task_id)] = int(count)
        return tree

    def _restore_node(self, saved: Mapping) -> None:
        node_id = str(saved.get("node_id"))
        derived_from = str(saved.get("derived_from"))
        placed_under = str(saved.get("placed_under"))
        observed_map = saved.get("observed") or {}
        inherited = set(saved.get("inherited") or ())
        derived = self._nodes.get(derived_from)
        evidence = {}
        passed = []
        for task in self.task_ids:
            obs = Observation.from_state(observed_map.get(task, {}))
            if task in inherited and derived is not None and task in derived.evidence:
                parent_ev = derived.evidence.get(task)
                effective = parent_ev.effective
                source = parent_ev.count_source
            else:
                effective = obs
                source = node_id
            evidence[task] = TaskEvidence(observed=obs, effective=effective, count_source=source)
            if self.gap.passed(effective.tally):
                passed.append(task)
        node = Node(
            node_id=node_id,
            snapshot_id=str(saved.get("snapshot_id")),
            derived_from=derived_from,
            placed_under=placed_under,
            derived_depth=int(saved.get("derived_depth", 1)),
            evidence=MappingProxyType(evidence),
            passed_tasks=tuple(passed),
            dead=bool(saved.get("dead", False)),
            placed=int(saved.get("placed", 0)),
        )
        self._nodes[node_id] = node
