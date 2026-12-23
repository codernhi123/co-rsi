# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Serializable hypothesis-tree state and coordinator views for Arbor."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

NODE_STATUSES = frozenset({"pending", "running", "done", "needs_retry", "merged", "pruned"})
CYCLE_STATUSES = frozenset({"done", "merged", "pruned", "failed", "needs_retry"})

_TRUTHY_OPTIONAL_FIELDS = ("insight", "result", "additional_context")
_PRESENT_OPTIONAL_FIELDS = ("test_score", "code_ref", "eval_id", "val_eval_id", "eval_status")


@dataclass
class IdeaNode:
    """Single research hypothesis node stored in the Arbor archive."""

    id: str
    parent_id: str | None
    children_ids: list[str] = field(default_factory=list)
    depth: int = 0
    hypothesis: str = ""
    status: str = "pending"
    insight: str = ""
    result: str = ""
    score: float | None = None
    score_split: str = "train"
    test_score: float | None = None
    code_ref: str | None = None
    eval_id: str | None = None
    val_eval_id: str | None = None
    eval_status: str | None = None
    attempt: int = 1
    additional_context: str = ""

    MUTABLE_FIELDS = frozenset(
        {
            "hypothesis",
            "status",
            "insight",
            "result",
            "score",
            "score_split",
            "test_score",
            "code_ref",
            "eval_id",
            "val_eval_id",
            "eval_status",
            "attempt",
            "additional_context",
        }
    )

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "parent_id": self.parent_id,
            "children_ids": list(self.children_ids),
            "depth": self.depth,
            "hypothesis": self.hypothesis,
            "status": self.status,
        }
        for attr in _TRUTHY_OPTIONAL_FIELDS:
            val = getattr(self, attr)
            if val:
                payload[attr] = val
        if self.score is not None:
            payload["score"] = self.score
            if self.score_split != "train":
                payload["score_split"] = self.score_split
        for attr in _PRESENT_OPTIONAL_FIELDS:
            val = getattr(self, attr)
            if val is not None:
                payload[attr] = val
        if self.attempt != 1:
            payload["attempt"] = self.attempt
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IdeaNode:
        return cls(
            id=str(data.get("id", "")),
            parent_id=data.get("parent_id"),
            children_ids=list(data.get("children_ids") or ()),
            depth=int(data.get("depth", 0)),
            hypothesis=str(data.get("hypothesis") or ""),
            status=str(data.get("status") or "pending"),
            insight=str(data.get("insight") or ""),
            result=str(data.get("result") or ""),
            score=data.get("score"),
            score_split=str(data.get("score_split") or "train"),
            test_score=data.get("test_score"),
            code_ref=data.get("code_ref"),
            eval_id=data.get("eval_id"),
            val_eval_id=data.get("val_eval_id"),
            eval_status=data.get("eval_status"),
            attempt=int(data.get("attempt", 1)),
            additional_context=str(data.get("additional_context") or ""),
        )


def _format_metric(value: float | None) -> str:
    return "N/A" if value is None else f"{value:.4f}"


def _clip_single_line(text: str, limit: int = 80) -> str:
    compact = " ".join(str(text).split())
    if len(compact) <= limit:
        return compact
    cut = max(0, limit - 3)
    return compact[:cut] + "..."


def _child_ordinal(parent_id: str, root_id: str, child_id: str) -> int | None:
    if parent_id == root_id:
        return int(child_id) if child_id.isdigit() else None
    prefix = f"{parent_id}."
    if not child_id.startswith(prefix):
        return None
    suffix = child_id[len(prefix):]
    return int(suffix) if suffix.isdigit() else None


def _default_tree_meta() -> dict[str, Any]:
    return {
        "baseline_score": None,
        "trunk_score": None,
        "val_baseline_score": None,
        "val_trunk_score": None,
        "trunk_snapshot_id": None,
        "trunk_train_eval_id": None,
        "trunk_val_eval_id": None,
        "metric_direction": "maximize",
        "primary_metric": None,
    }


def _collect_depth_histogram(nodes: dict[str, IdeaNode]) -> dict[int, dict[str, int]]:
    histogram: dict[int, dict[str, int]] = {}
    for item in nodes.values():
        if item.depth == 0:
            continue
        status_map = histogram.setdefault(item.depth, {})
        status_map[item.status] = status_map.get(item.status, 0) + 1
    return histogram


def _build_shape_lines(histogram: dict[int, dict[str, int]], max_depth: int | None) -> list[str]:
    if not histogram:
        return []
    cap_label = "unlimited" if max_depth is None else str(max_depth)
    segments = [f"max_depth={cap_label}"]
    for level, status_map in sorted(histogram.items()):
        total = sum(status_map.values())
        breakdown = ", ".join(f"{cnt} {st}" for st, cnt in sorted(status_map.items()))
        segments.append(f"depth-{level}: {total} ({breakdown})")
    return ["## TREE SHAPE", " | ".join(segments), ""]


def _build_pruned_lines(nodes: dict[str, IdeaNode]) -> list[str]:
    pruned: list[IdeaNode] = []
    for item in nodes.values():
        if item.status == "pruned" and (item.insight or item.hypothesis):
            pruned.append(item)
    if not pruned:
        return []
    out = [
        f"## PRUNED LESSONS ({len(pruned)} failed/abandoned branches — avoid repeating "
        "the same underlying mechanism unless directly addressing the failure cause)"
    ]
    for item in pruned:
        summary = _clip_single_line(item.hypothesis, 120)
        lesson = _clip_single_line(item.insight or "(no insight recorded)", 220)
        out.append(f"- [{item.id}] {summary}")
        out.append(f"  lesson: {lesson}")
    out.append("")
    return out


def _build_validated_lines(nodes: dict[str, IdeaNode], root_id: str) -> list[str]:
    findings: list[IdeaNode] = []
    for item in nodes.values():
        if item.id == root_id or not item.insight:
            continue
        if item.status in ("merged", "done"):
            findings.append(item)
    if not findings:
        return []
    out = [
        f"## VALIDATED FINDINGS ({len(findings)} evaluated branches — prefer building on "
        "merged trunk gains; treat unmerged train-only improvements cautiously)"
    ]
    for item in findings:
        metrics: list[str] = [item.status, item.id]
        if item.score is not None:
            metrics.append(f"train={item.score:.4f}")
        if item.test_score is not None:
            metrics.append(f"val={item.test_score:.4f}")
        out.append(f"- [{' '.join(metrics)}] {_clip_single_line(item.hypothesis, 120)}")
        out.append(f"  finding: {_clip_single_line(item.insight, 220)}")
    out.append("")
    return out


def _format_tree_banner(
    meta: dict[str, Any],
    total_nodes: int,
    counts: Counter[str],
    best: IdeaNode | None,
) -> str:
    fields = [
        f"train_baseline={_format_metric(meta.get('baseline_score'))}",
        f"train_trunk={_format_metric(meta.get('trunk_score'))}",
        f"val_baseline={_format_metric(meta.get('val_baseline_score'))}",
        f"val_trunk={_format_metric(meta.get('val_trunk_score'))}",
        f"direction={meta.get('metric_direction', 'maximize')}",
        f"nodes={total_nodes}",
    ]
    tally = " ".join(f"{name}={qty}" for name, qty in sorted(counts.items()))
    if tally:
        fields.append(tally)
    if best is not None:
        fields.append(f"best_train={best.id}({_format_metric(best.score)})")
    return f"TREE ({', '.join(fields)}):"


def _format_frontier_blocks(pending: list[IdeaNode], retries: list[IdeaNode]) -> list[str]:
    footer: list[str] = []
    if pending:
        footer.append("")
        footer.append(f"PENDING LEAVES ({len(pending)}):")
        for leaf in pending:
            footer.append(f"  {leaf.id} (depth={leaf.depth}): {_clip_single_line(leaf.hypothesis, 100)}")
    if retries:
        footer.append("")
        footer.append(f"NEEDS_RETRY NODES ({len(retries)}):")
        for retry in retries:
            detail = _clip_single_line(retry.result or retry.hypothesis, 100)
            footer.append(f"  {retry.id} (attempt={retry.attempt}): {detail}")
    return footer


class IdeaTree:
    """In-memory hypothesis tree persisted across CO-RSI rounds via JSON."""

    VERSION = 3

    def __init__(
        self,
        root: IdeaNode,
        *,
        max_depth: int | None = 2,
        meta: dict[str, Any] | None = None,
    ) -> None:
        self._nodes: dict[str, IdeaNode] = {root.id: root}
        self.root_id: str = root.id
        self.max_depth: int | None = max_depth
        self.meta: dict[str, Any] = {**_default_tree_meta(), **(meta or {})}

    def get_node(self, node_id: str) -> IdeaNode | None:
        return self._nodes.get(node_id)

    def get_root(self) -> IdeaNode:
        root = self._nodes.get(self.root_id)
        if root is None:
            raise KeyError(f"Root node {self.root_id!r} missing from tree")
        return root

    def get_children(self, node_id: str) -> list[IdeaNode]:
        parent = self._nodes.get(node_id)
        if parent is None:
            return []
        result: list[IdeaNode] = []
        for cid in parent.children_ids:
            child = self._nodes.get(cid)
            if child is not None:
                result.append(child)
        return result

    def get_all_nodes(self) -> list[IdeaNode]:
        return list(self._nodes.values())

    def get_nodes_by_status(self, status: str) -> list[IdeaNode]:
        matched: list[IdeaNode] = []
        for item in self._nodes.values():
            if item.status == status:
                matched.append(item)
        return matched

    def get_pending_leaves(self) -> list[IdeaNode]:
        """Return unexpanded pending nodes below ROOT."""
        leaves: list[IdeaNode] = []
        for item in self._nodes.values():
            if item.status == "pending" and not item.children_ids and item.depth > 0:
                leaves.append(item)
        return leaves

    def get_executable_pending_leaves(self) -> list[IdeaNode]:
        """Return pending leaves eligible for executor dispatch under max_depth."""
        leaves = self.get_pending_leaves()
        if self.max_depth is None:
            return leaves
        eligible: list[IdeaNode] = []
        for item in leaves:
            if item.depth == self.max_depth:
                eligible.append(item)
        return eligible

    def get_retryable_nodes(self, max_retries: int) -> list[IdeaNode]:
        """Return needs_retry leaves that still have retry budget."""
        retryable: list[IdeaNode] = []
        for item in self._nodes.values():
            if item.status != "needs_retry" or item.children_ids or item.depth <= 0:
                continue
            if item.attempt > max_retries:
                continue
            if self.max_depth is not None and item.depth != self.max_depth:
                continue
            retryable.append(item)
        return retryable

    def get_path_to_root(self, node_id: str) -> list[IdeaNode]:
        chain: list[IdeaNode] = []
        visited: set[str] = set()
        cursor = self._nodes.get(node_id)
        while cursor is not None and cursor.id not in visited:
            visited.add(cursor.id)
            chain.append(cursor)
            if cursor.parent_id is None:
                break
            cursor = self._nodes.get(cursor.parent_id)
        return chain

    def gather_ancestor_insights(self, node_id: str) -> str:
        """Render ancestor insights ordered from ROOT down to immediate parent."""
        ancestors = self.get_path_to_root(node_id)[1:]
        bullets: list[str] = []
        for ancestor in reversed(ancestors):
            if ancestor.insight:
                bullets.append(f"- {ancestor.id}: {ancestor.insight}")
        if not bullets:
            return ""
        return "## Insights from Prior Experiments\n\n" + "\n".join(bullets)

    def _minimize_metric(self) -> bool:
        return self.meta.get("metric_direction", "maximize") == "minimize"

    def is_improvement(self, new_score: float, old_score: float) -> bool:
        if self._minimize_metric():
            return new_score < old_score
        return new_score > old_score

    def score_delta(self, new_score: float, old_score: float) -> float:
        """Positive delta always denotes improvement regardless of metric direction."""
        if self._minimize_metric():
            return old_score - new_score
        return new_score - old_score

    def get_best_done_node(self) -> IdeaNode | None:
        best: IdeaNode | None = None
        best_key: tuple[float, str] | None = None
        minimize = self._minimize_metric()
        for item in self._nodes.values():
            if item.id == self.root_id or item.score is None:
                continue
            if item.status not in ("done", "merged"):
                continue
            rank_score = item.score if minimize else -item.score
            key = (rank_score, item.id)
            if best_key is None or key < best_key:
                best_key = key
                best = item
        return best

    def meets_merge_threshold(
        self,
        dev_score: float,
        trunk_score: float,
        *,
        threshold: float,
        mode: str = "absolute",
    ) -> bool:
        """Return True when Train gain clears the configured merge-gate threshold."""
        if not self.is_improvement(dev_score, trunk_score):
            return False
        gain = self.score_delta(dev_score, trunk_score)
        if threshold <= 0:
            return gain > 0
        if mode == "relative":
            baseline_mag = abs(trunk_score)
            required = baseline_mag * threshold if baseline_mag > 0 else threshold
            return gain >= required
        return gain >= threshold

    def completed_cycles(self) -> int:
        """Count executed or terminal executable nodes consuming cycle budget."""
        total = 0
        for item in self._nodes.values():
            if item.id == self.root_id:
                continue
            if self.max_depth is not None and item.depth < self.max_depth and item.score is None:
                continue
            if item.status in CYCLE_STATUSES:
                total += 1
        return total

    def next_child_id(self, parent_id: str) -> str:
        parent = self._nodes.get(parent_id)
        if parent is None:
            raise ValueError(f"Parent node {parent_id!r} not found")
        highest = 0
        for cid in parent.children_ids:
            ordinal = _child_ordinal(parent_id, self.root_id, cid)
            if ordinal is not None and ordinal > highest:
                highest = ordinal
        nxt = highest + 1
        return str(nxt) if parent_id == self.root_id else f"{parent_id}.{nxt}"

    def add_child(
        self,
        parent_id: str,
        hypothesis: str,
        *,
        additional_context: str = "",
    ) -> IdeaNode:
        parent = self._nodes.get(parent_id)
        if parent is None:
            raise ValueError(f"Parent node {parent_id!r} not found")
        child_depth = parent.depth + 1
        if self.max_depth is not None and child_depth > self.max_depth:
            raise ValueError(f"Depth {child_depth} exceeds configured max_depth {self.max_depth}")
        cid = self.next_child_id(parent_id)
        child = IdeaNode(
            id=cid,
            parent_id=parent_id,
            depth=child_depth,
            hypothesis=hypothesis.strip(),
            status="pending",
            additional_context=additional_context.strip(),
        )
        self._nodes[cid] = child
        if cid not in parent.children_ids:
            parent.children_ids.append(cid)
        return child

    def update_node(self, node_id: str, **updates: Any) -> IdeaNode:
        target = self._nodes.get(node_id)
        if target is None:
            raise ValueError(f"Unknown node {node_id!r}")
        for field_name, value in updates.items():
            if field_name not in IdeaNode.MUTABLE_FIELDS:
                raise ValueError(f"Field {field_name!r} is not mutable on IdeaNode")
            if field_name == "status" and value not in NODE_STATUSES:
                raise ValueError(f"Unsupported node status {value!r}")
            setattr(target, field_name, value)
        return target

    def prune_node(self, node_id: str, reason: str = "") -> list[str]:
        target = self._nodes.get(node_id)
        if target is None:
            raise ValueError(f"Unknown node {node_id!r}")
        if node_id == self.root_id:
            raise ValueError("Cannot prune ROOT node")
        if target.status == "merged":
            raise ValueError(f"Cannot prune merged node {node_id!r}")

        pruned_ids: list[str] = []
        stack = [node_id]
        while stack:
            current_id = stack.pop()
            current = self._nodes.get(current_id)
            if current is None or current.status == "merged":
                continue
            current.status = "pruned"
            if reason and current_id == node_id:
                marker = f"[Pruned: {reason}]"
                if marker not in current.insight:
                    current.insight = f"{current.insight}\n{marker}".strip()
            pruned_ids.append(current_id)
            stack.extend(reversed(current.children_ids))
        return pruned_ids

    def to_dict(self) -> dict[str, Any]:
        serialized_nodes: dict[str, dict[str, Any]] = {}
        for nid, item in self._nodes.items():
            serialized_nodes[nid] = item.to_dict()
        return {
            "version": self.VERSION,
            "meta": dict(self.meta),
            "root_id": self.root_id,
            "max_depth": self.max_depth,
            "nodes": serialized_nodes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> IdeaTree:
        root_id = str(data.get("root_id", "ROOT"))
        raw_nodes = data.get("nodes") or {}
        root_payload = raw_nodes.get(root_id)
        if root_payload is None:
            raise KeyError(f"Serialized tree is missing root node {root_id!r}")
        tree = cls(
            root=IdeaNode.from_dict(root_payload),
            max_depth=data.get("max_depth"),
            meta=dict(data.get("meta") or {}),
        )
        for nid, payload in raw_nodes.items():
            if str(nid) != root_id:
                tree._nodes[str(nid)] = IdeaNode.from_dict(payload)
        return tree

    def get_constraints_block(self) -> str:
        """Build the coordinator constraint digest from persisted tree state."""
        sections: list[str] = []
        sections.extend(_build_shape_lines(_collect_depth_histogram(self._nodes), self.max_depth))

        root = self.get_root()
        if root.insight:
            sections.extend(
                [
                    "## ROOT INSIGHT (global priors synthesized so far)",
                    root.insight.strip(),
                    "",
                ]
            )

        sections.extend(_build_pruned_lines(self._nodes))
        sections.extend(_build_validated_lines(self._nodes, self.root_id))

        if not sections:
            return (
                "No accumulated tree insights yet. Start by analyzing baseline failures "
                "and proposing diverse initial directions."
            )
        return "\n".join(sections).rstrip()

    def to_markdown(self) -> str:
        """Render the full tree into a readable Markdown report artifact."""
        summary_bar = " | ".join(
            [
                f"**Train Baseline**: {_format_metric(self.meta.get('baseline_score'))}",
                f"**Train Trunk**: {_format_metric(self.meta.get('trunk_score'))}",
                f"**Val Baseline**: {_format_metric(self.meta.get('val_baseline_score'))}",
                f"**Val Trunk**: {_format_metric(self.meta.get('val_trunk_score'))}",
            ]
        )
        out = ["# Arbor Hypothesis Tree\n", f"{summary_bar}\n"]
        self._append_markdown_branch(self.get_root(), out, level=2)
        return "\n".join(out)

    def _append_markdown_branch(self, item: IdeaNode, out: list[str], *, level: int) -> None:
        hashes = "#" * min(level, 6)
        badges: list[str] = []
        if item.score is not None:
            badges.append(f"train={item.score:.4f}")
        if item.test_score is not None:
            badges.append(f"val={item.test_score:.4f}")
        score_tag = f" ({', '.join(badges)})" if badges else ""
        out.append(f"{hashes} {item.id}: {item.hypothesis} [{item.status.upper()}]{score_tag}\n")
        for label, content in (
            ("Insight", item.insight),
            ("Result", item.result),
            ("Snapshot", f"`{item.code_ref}`" if item.code_ref else ""),
        ):
            if content:
                out.append(f"**{label}**: {content}\n")
        for child in self.get_children(item.id):
            self._append_markdown_branch(child, out, level=level + 1)

    def node_detail(self, node_id: str) -> str:
        """Return a multi-line inspection card for a single tree node."""
        item = self._nodes.get(node_id)
        if item is None:
            return f"Error: Node {node_id!r} not found"
        rows = [
            f"Node: {item.id} (depth={item.depth}, status={item.status}, attempt={item.attempt})",
            f"  Hypothesis: {item.hypothesis}",
        ]
        optional_rows = (
            ("Insight", item.insight),
            ("Result", item.result),
            ("Train Score", f"{item.score:.4f}" if item.score is not None else ""),
            ("Val Merge-Gate Score", f"{item.test_score:.4f}" if item.test_score is not None else ""),
            ("Snapshot", item.code_ref or ""),
            ("Children", ", ".join(item.children_ids)),
        )
        for label, value in optional_rows:
            if value:
                rows.append(f"  {label}: {value}")
        return "\n".join(rows)

    def to_compact_summary(self) -> str:
        """Render a concise outline of scores, hierarchy, and executable frontier."""
        non_root_statuses = [item.status for item in self._nodes.values() if item.depth > 0]
        banner = _format_tree_banner(
            self.meta,
            len(self._nodes),
            Counter(non_root_statuses),
            self.get_best_done_node(),
        )
        trunk = self.meta.get("trunk_score")
        rows = [banner]
        stack: list[tuple[IdeaNode, int]] = [(self.get_root(), 0)]
        while stack:
            current, indent = stack.pop()
            rows.append(self._format_outline_row(current, indent, trunk))
            for child in reversed(self.get_children(current.id)):
                stack.append((child, indent + 1))
        rows.extend(_format_frontier_blocks(self.get_pending_leaves(), self.get_nodes_by_status("needs_retry")))
        return "\n".join(rows)

    def _format_outline_row(self, item: IdeaNode, indent: int, trunk_score: float | None) -> str:
        metrics = ""
        if item.score is not None:
            if trunk_score is not None and item.id != self.root_id:
                gain = self.score_delta(item.score, trunk_score)
                metrics = f" (train={item.score:.4f}, gain={gain:+.4f})"
            else:
                metrics = f" (train={item.score:.4f})"
        if item.test_score is not None:
            metrics = f"{metrics} [val={item.test_score:.4f}]"
        note = f" | {_clip_single_line(item.insight, 90)}" if item.insight else ""
        return f"{'  ' * indent}{item.id} [{item.status}]{metrics}: {_clip_single_line(item.hypothesis, 90)}{note}"
