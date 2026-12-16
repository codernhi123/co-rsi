# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The "Search tree" block shown to the Wallace RSI proposer and research subagents.

Ported from upstream ``proposer_core/search_tree.py`` with unified attempt IDs so
an open draw keeps the exact same ID once placed into the tree.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from typing import Any

from .tree import BLANK_ROOT, SEED, SearchTree

#: Placement reasons rendered in prompt language (see upstream PROMPT_TERMS.md).
REASONS: dict[str, str] = {
    "candidate_improved_derived_from_node": "beat its parent",
    "candidate_climbed_to_lowest_improving_ancestor": "climbed: beat a node above its parent",
    "candidate_matched_derived_from_node": "tied its parent: no task gained or lost",
    "candidate_climbed_to_lowest_matched_ancestor": "climbed: tied a node above its parent",
    "candidate_started_new_lineage": "started a new lineage",
    "blank_root_gate_net_passes_below_threshold": "passes too few tasks more than its parent",
    "blank_root_gate_no_gain_against_derived_from_node": "no gain over its parent",
    "blank_root_gate_no_gain_against_seed": "no gain over the seed",
    "blank_root_gate_loss_budget_exceeded": "lost too many tasks against its parent",
}


def draw_node_id(draw: int) -> str:
    """Canonical node/draw identifier used consistently before and after placement."""
    return f"attempt-{int(draw):08d}"


def tree_view(tree: SearchTree, placements: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Build the renderer input state from a live SearchTree and placement records."""
    nodes = []
    for node in tree.nodes:
        info = placements.get(node.node_id) or {}
        nodes.append(
            dict(
                node_id=node.node_id,
                parent_id=node.placed_under,
                derived_from_id=node.derived_from,
                placed=node.placed,
                dead=node.dead,
                pass_task_ids=list(node.passed_tasks),
                placement=dict(reason=str(info.get("reason") or "")),
            )
        )
    open_draws = [dict(draw=draw.number, node_id=draw.derived_from) for draw in tree.open_draws]
    return dict(tree=dict(seed_id=SEED, nodes=nodes), open_draws=open_draws)


def render_search_tree(
    state: Mapping[str, Any],
    *,
    derived_from_id: str,
    draw: int,
    max_chars: int,
) -> str:
    """Render the Search tree block for draw ``draw`` of ``derived_from_id``."""
    return _SearchTree(state, derived_from_id=derived_from_id, draw=draw).text(max_chars)


class _SearchTree:
    def __init__(self, state: Mapping[str, Any], *, derived_from_id: str, draw: int) -> None:
        tree = state.get("tree") or {}
        self.seed_id = str(tree.get("seed_id") or "")
        self.derived_from_id = derived_from_id
        self.this_draw = draw_node_id(draw)
        self.nodes: dict[str, Mapping[str, Any]] = {}
        for node in tree.get("nodes") or ():
            self.nodes[str(node.get("node_id"))] = node
        self.children: dict[str, list[str]] = {}
        self.under: dict[str, str] = {}
        self.derived_from: dict[str, str] = {}
        self.recency: dict[str, tuple[int, int]] = {}

        ordered = sorted(self.nodes.items(), key=lambda pair: _placed(pair[1]))
        for node_id, node in ordered:
            self._attach(node_id, str(node.get("parent_id") or BLANK_ROOT))
            self.recency[node_id] = (0, _placed(node))
            derived = str(node.get("derived_from_id") or "")
            if derived in self.nodes:
                self.derived_from[node_id] = derived

        opened: dict[str, tuple[int, str]] = {}
        for item in state.get("open_draws") or ():
            number = int(item.get("draw", 0))
            cand_id = draw_node_id(number)
            opened[cand_id] = (number, str(item.get("node_id") or ""))
        opened.setdefault(self.this_draw, (int(draw), derived_from_id))
        self.open_draws = set(opened)
        for candidate_id, (number, base_id) in sorted(opened.items()):
            self._attach(candidate_id, base_id)
            self.derived_from[candidate_id] = base_id
            self.recency[candidate_id] = (1, number)
        self.lineage = self._lineage()

    def _attach(self, item: str, under: str) -> None:
        self.under[item] = under
        self.children.setdefault(under, []).append(item)

    def _lineage(self) -> list[str]:
        lineage = []
        node_id = self.derived_from_id
        seen = set()
        while node_id != BLANK_ROOT and node_id in self.under and node_id not in seen:
            seen.add(node_id)
            lineage.append(node_id)
            node_id = self.under.get(node_id, BLANK_ROOT)
        return lineage

    def text(self, max_chars: int) -> str:
        everything = set(self.under) | {BLANK_ROOT}
        tree = self._render(everything)
        if len(tree) <= max_chars:
            return f"{self._totals()}\n{tree}"
        kept = {BLANK_ROOT, self.derived_from_id, self.this_draw}
        if self.lineage:
            kept.add(self.lineage[-1])
        distance = self._distances()
        default_dist = len(self.under)

        def _order(item: str) -> tuple:
            rec = self.recency.get(item, (0, 0))
            return (distance.get(item, default_dist), -rec[0], -rec[1])

        rest = sorted((item for item in self.under if item not in kept), key=_order)
        tree = self._render(kept)
        for item in rest:
            kept.add(item)
            longer = self._render(kept)
            if len(longer) > max_chars:
                break
            tree = longer
        return f"{self._totals()}\n{tree}"

    def _distances(self) -> dict[str, int]:
        along_tree = _hops(self.derived_from_id, self.under)
        along_draws = _hops(self.derived_from_id, self.derived_from)
        limit = len(self.under)
        result = {}
        for item in along_tree.keys() | along_draws.keys():
            result[item] = min(along_tree.get(item, limit), along_draws.get(item, limit))
        return result

    def _totals(self) -> str:
        dead = sum(1 for node in self.nodes.values() if node.get("dead"))
        opened = len(self.open_draws)
        verb = "is" if opened == 1 else "are"
        return (
            f"The tree has {_plural(len(self.nodes), 'node')} ({len(self.nodes) - dead} live, {dead} dead); "
            f"{_plural(opened, 'draw')} {verb} open, this one included."
        )

    def _render(self, shown: set[str]) -> str:
        lines = [BLANK_ROOT]
        self._walk(BLANK_ROOT, "", shown, lines)
        return "\n".join(lines)

    def _walk(self, item: str, prefix: str, shown: set[str], lines: list[str]) -> None:
        entries: list[tuple[str, Any]] = []
        nodes = 0
        draws = 0
        for child in self.children.get(item, ()):
            if child in shown:
                entries.append(("item", child))
                continue
            hidden_nodes, hidden_draws, below = self._hidden(child, shown)
            if below:
                entries.append(("tag", (hidden_nodes, hidden_draws, below)))
            else:
                nodes += hidden_nodes
                draws += hidden_draws
        if nodes or draws:
            entries.append(("tag", (nodes, draws, [])))
        for index, (kind, value) in enumerate(entries):
            last = index == len(entries) - 1
            branch, indent = ("└── ", "    ") if last else ("├── ", "│   ")
            if kind == "item":
                lines.append(f"{prefix}{branch}{self._line(value)}")
                self._walk(value, prefix + indent, shown, lines)
                continue
            hidden_nodes, hidden_draws, below = value
            lines.append(f"{prefix}{branch}{_tag(hidden_nodes, hidden_draws)}")
            for number, item_below in enumerate(below):
                end = number == len(below) - 1
                sub_branch = "└── " if end else "├── "
                sub_indent = "    " if end else "│   "
                lines.append(f"{prefix}{indent}{sub_branch}{self._line(item_below)}")
                self._walk(item_below, prefix + indent + sub_indent, shown, lines)

    def _hidden(self, top: str, shown: set[str]) -> tuple[int, int, list[str]]:
        nodes = 0
        draws = 0
        below: list[str] = []
        stack = [top]
        while stack:
            item = stack.pop()
            if item in self.open_draws:
                draws += 1
            else:
                nodes += 1
            for child in reversed(self.children.get(item, ())):
                if child in shown:
                    below.append(child)
                else:
                    stack.append(child)
        below.sort(key=lambda item: self.recency.get(item, (0, 0)))
        return nodes, draws, below

    def _line(self, item: str) -> str:
        if item == self.this_draw:
            return f"{item}  ◀ THIS DRAW: the candidate you are writing, not placed yet"
        if item in self.open_draws:
            return f"{item}  open draw, not placed yet"
        node = self.nodes.get(item) or {}
        passes = len(node.get("pass_task_ids") or ())
        parts = ["DEAD" if node.get("dead") else "LIVE", f"passes {_plural(passes, 'task')}"]
        derived = str(node.get("derived_from_id") or "")
        parent_id = str(node.get("parent_id") or "")
        if derived and derived != parent_id and derived != BLANK_ROOT:
            parts.append(f"parent {derived}")
        if item == self.seed_id:
            parts.append("seed")
        else:
            placement = node.get("placement") or {}
            reason = str(placement.get("reason") or node.get("dead_reason") or "")
            if reason:
                parts.append(REASONS.get(reason, reason))
        line = f"{item}  {' | '.join(parts)}"
        if item == self.derived_from_id:
            return f"{line}  ◀ PARENT: your candidate starts as a copy of this node"
        if item in self.lineage:
            return f"{line}  (lineage)"
        return line


def _hops(start: str, links: Mapping[str, str]) -> dict[str, int]:
    neighbours: dict[str, list[str]] = {}
    for item, other in links.items():
        neighbours.setdefault(item, []).append(other)
        neighbours.setdefault(other, []).append(item)
    distance = {start: 0}
    queue = deque([start])
    while queue:
        item = queue.popleft()
        step = distance.get(item, 0) + 1
        for other in neighbours.get(item, ()):
            if other not in distance:
                distance[other] = step
                queue.append(other)
    return distance


def _placed(node: Mapping[str, Any]) -> int:
    return int(node.get("placed", node.get("draw", 0)) or 0)


def _tag(nodes: int, draws: int) -> str:
    parts = [_plural(nodes, "node")] if nodes else []
    if draws:
        parts.append(_plural(draws, "open draw"))
    return f"[{', '.join(parts)}]"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"
