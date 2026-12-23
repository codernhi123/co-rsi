# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Population archive, parent selection, task pool, recombination, and shared memory for DarwinX."""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass, field
from typing import Any

DEFAULT_CAPABILITY_CLUSTERS: dict[str, tuple[str, ...]] = {
    "math-numeric": ("math", "numeric", "calc", "matrix", "stat", "algebra", "prob"),
    "code-systems": ("code", "compile", "build", "shell", "cli", "debug", "script", "patch"),
    "retrieval-qa": ("search", "qa", "retrieve", "reason", "multihop", "fact", "doc"),
    "structured-text": ("json", "yaml", "xml", "html", "parse", "format", "regex", "text"),
    "data-query": ("sql", "table", "query", "schema", "csv", "parquet", "db"),
}


@dataclass
class DarwinXNode:
    """First-class archive node representing an evaluated harness variant."""

    node_id: str
    snapshot_id: str
    parent_id: str | None
    attempt_id: str | None
    status: str  # completed | archived | no_change | rejected | poisoned
    node_class: str  # root | improver | neutral | stepping_stone | specialist | archived | poisoned
    variant_kind: str  # ROOT | ADDITIVE | PRUNE | CONSOLIDATE | MERGE
    score: float
    net_gain: float
    cumulative_gain: float
    bounded_regression: float
    surface: str = "none"
    secondary_parent_ids: list[str] = field(default_factory=list)
    solved_tasks: list[str] = field(default_factory=list)
    partial_tasks: list[str] = field(default_factory=list)
    failed_tasks: list[str] = field(default_factory=list)
    improved_tasks: list[str] = field(default_factory=list)
    regressed_tasks: list[str] = field(default_factory=list)
    task_rates: dict[str, float] = field(default_factory=dict)
    eval_ids: list[str] = field(default_factory=list)
    primary_eval_id: str | None = None
    complexity: dict[str, int] = field(default_factory=dict)
    lesson: str = ""
    rationale: str = ""
    created_step: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "snapshot_id": self.snapshot_id,
            "parent_id": self.parent_id,
            "attempt_id": self.attempt_id,
            "status": self.status,
            "node_class": self.node_class,
            "variant_kind": self.variant_kind,
            "score": self.score,
            "net_gain": self.net_gain,
            "cumulative_gain": self.cumulative_gain,
            "bounded_regression": self.bounded_regression,
            "surface": self.surface,
            "secondary_parent_ids": list(self.secondary_parent_ids),
            "solved_tasks": list(self.solved_tasks),
            "partial_tasks": list(self.partial_tasks),
            "failed_tasks": list(self.failed_tasks),
            "improved_tasks": list(self.improved_tasks),
            "regressed_tasks": list(self.regressed_tasks),
            "task_rates": dict(self.task_rates),
            "eval_ids": list(self.eval_ids),
            "primary_eval_id": self.primary_eval_id,
            "complexity": dict(self.complexity),
            "lesson": self.lesson,
            "rationale": self.rationale,
            "created_step": self.created_step,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> DarwinXNode:
        return cls(
            node_id=str(payload["node_id"]),
            snapshot_id=str(payload["snapshot_id"]),
            parent_id=payload.get("parent_id"),
            attempt_id=payload.get("attempt_id"),
            status=str(payload.get("status", "archived")),
            node_class=str(payload.get("node_class", "archived")),
            variant_kind=str(payload.get("variant_kind", "ADDITIVE")),
            score=float(payload.get("score", 0.0)),
            net_gain=float(payload.get("net_gain", 0.0)),
            cumulative_gain=float(payload.get("cumulative_gain", 0.0)),
            bounded_regression=float(payload.get("bounded_regression", 0.0)),
            surface=str(payload.get("surface", "none")),
            secondary_parent_ids=list(payload.get("secondary_parent_ids") or ()),
            solved_tasks=list(payload.get("solved_tasks") or ()),
            partial_tasks=list(payload.get("partial_tasks") or ()),
            failed_tasks=list(payload.get("failed_tasks") or ()),
            improved_tasks=list(payload.get("improved_tasks") or ()),
            regressed_tasks=list(payload.get("regressed_tasks") or ()),
            task_rates={str(k): float(v) for k, v in (payload.get("task_rates") or {}).items()},
            eval_ids=list(payload.get("eval_ids") or ()),
            primary_eval_id=payload.get("primary_eval_id"),
            complexity=dict(payload.get("complexity") or {}),
            lesson=str(payload.get("lesson") or ""),
            rationale=str(payload.get("rationale") or ""),
            created_step=int(payload.get("created_step", 0)),
        )


def _hash_unit(key: str) -> float:
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") / 0xFFFFFFFF


def _tiebreak(key: str, node_id: str) -> str:
    return hashlib.sha256(f"{key}:{node_id}".encode()).hexdigest()


def task_cluster(task_id: str, custom_clusters: dict[str, list[str]] | None = None) -> str:
    """Assign a task to its capability cluster, falling back to 'misc'."""
    lowered = task_id.lower()
    clusters = custom_clusters if custom_clusters else DEFAULT_CAPABILITY_CLUSTERS
    for name, substrings in sorted(clusters.items()):
        if any(sub in lowered for sub in substrings):
            return name
    return "misc"


def build_fixed_panel(train_tasks: tuple[str, ...], panel_size: int, seed: int) -> tuple[str, ...]:
    """Deterministically build a shared evaluation panel from frozen Train tasks."""
    ordered = list(dict.fromkeys(train_tasks))
    if panel_size <= 0 or panel_size >= len(ordered):
        return tuple(ordered)
    rng = random.Random(f"darwinx-panel:{seed}:{panel_size}")
    return tuple(sorted(rng.sample(ordered, panel_size)))


def classify_node(
    candidate_solved: set[str],
    parent_solved: set[str],
    sibling_solved_union: set[str],
    *,
    is_poisoned: bool = False,
) -> str:
    """Classify a scored child per DarwinX paper Section 2.3 and Figure 3."""
    if is_poisoned:
        return "poisoned"
    if candidate_solved - sibling_solved_union:
        return "specialist"
    if candidate_solved > parent_solved:
        return "improver"
    if candidate_solved == parent_solved:
        return "neutral"
    if candidate_solved < parent_solved:
        return "stepping_stone"
    return "archived"


class DarwinXArchive:
    """Serializable population genealogy archive and shared collective memory K_g."""

    def __init__(
        self,
        *,
        nodes: dict[str, DarwinXNode] | None = None,
        root_id: str | None = None,
        lessons: list[dict[str, Any]] | None = None,
        task_stats: dict[str, dict[str, int]] | None = None,
        attempted_merges: list[list[str]] | None = None,
        failure_theme_digest: str = "",
        failure_theme_tally: dict[str, int] | None = None,
        eval_ids: list[str] | None = None,
        next_node_seq: int = 1,
    ) -> None:
        self.nodes: dict[str, DarwinXNode] = dict(nodes or {})
        self.root_id = root_id
        self.lessons: list[dict[str, Any]] = list(lessons or [])
        self.task_stats: dict[str, dict[str, int]] = dict(task_stats or {})
        self.attempted_merges: list[list[str]] = list(attempted_merges or [])
        self.failure_theme_digest = failure_theme_digest
        self.failure_theme_tally: dict[str, int] = dict(failure_theme_tally or {})
        self.eval_ids: list[str] = list(eval_ids or [])
        self.next_node_seq = int(next_node_seq)

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_id": self.root_id,
            "nodes": [node.to_dict() for _nid, node in sorted(self.nodes.items())],
            "lessons": list(self.lessons),
            "task_stats": dict(self.task_stats),
            "attempted_merges": [list(pair) for pair in self.attempted_merges],
            "failure_theme_digest": self.failure_theme_digest,
            "failure_theme_tally": dict(self.failure_theme_tally),
            "eval_ids": list(self.eval_ids),
            "next_node_seq": self.next_node_seq,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> DarwinXArchive:
        nodes = {}
        for raw in payload.get("nodes") or ():
            node = DarwinXNode.from_dict(raw)
            nodes[node.node_id] = node
        return cls(
            nodes=nodes,
            root_id=payload.get("root_id"),
            lessons=list(payload.get("lessons") or ()),
            task_stats=dict(payload.get("task_stats") or {}),
            attempted_merges=[list(pair) for pair in (payload.get("attempted_merges") or ())],
            failure_theme_digest=str(payload.get("failure_theme_digest") or ""),
            failure_theme_tally=dict(payload.get("failure_theme_tally") or {}),
            eval_ids=list(payload.get("eval_ids") or ()),
            next_node_seq=int(payload.get("next_node_seq", len(nodes) + 1)),
        )

    def allocate_node_id(self, prefix: str = "node") -> str:
        node_id = f"{prefix}-{self.next_node_seq}"
        self.next_node_seq += 1
        return node_id

    def add_eval_id(self, eval_id: str | None) -> None:
        if eval_id and eval_id not in self.eval_ids:
            self.eval_ids.append(eval_id)

    def add_node(self, node: DarwinXNode) -> None:
        self.nodes[node.node_id] = node
        if node.parent_id is None and self.root_id is None:
            self.root_id = node.node_id
        for eid in node.eval_ids:
            self.add_eval_id(eid)
        self._update_task_stats(node)

    def _update_task_stats(self, node: DarwinXNode) -> None:
        if node.status != "completed":
            return
        solved_set = set(node.solved_tasks)
        regressed_set = set(node.regressed_tasks)
        for task_id in sorted(node.task_rates):
            entry = self.task_stats.setdefault(task_id, {"evals": 0, "failures": 0, "regressions": 0})
            entry["evals"] = int(entry.get("evals", 0)) + 1
            if task_id not in solved_set:
                entry["failures"] = int(entry.get("failures", 0)) + 1
            if task_id in regressed_set:
                entry["regressions"] = int(entry.get("regressions", 0)) + 1

    def record_lesson(
        self,
        *,
        node_id: str,
        kind: str,
        surface: str,
        variant_kind: str,
        rationale: str,
        lesson: str,
        next_directive: str,
        improved: list[str],
        regressed: list[str],
        max_entries: int,
    ) -> None:
        """Update population-wide shared memory K_g (even for rejected/poisoned nodes)."""
        entry = {
            "node_id": node_id,
            "kind": kind,
            "surface": surface,
            "variant_kind": variant_kind,
            "rationale": rationale[:300],
            "lesson": lesson[:350],
            "next_directive": next_directive[:240],
            "improved": list(improved[:8]),
            "regressed": list(regressed[:8]),
        }
        self.lessons.append(entry)
        if len(self.lessons) > max_entries:
            excess = len(self.lessons) - max_entries
            self.lessons = self.lessons[excess:]

    def render_collective_knowledge(self, *, max_entries: int = 12, include_themes: bool = True) -> str:
        """Render population memory K_g for proposer and reasoned verifier."""
        sections: list[str] = []
        if include_themes and self.failure_theme_digest:
            sections.append(self.failure_theme_digest)
        recent = self.lessons[-max_entries:] if max_entries > 0 else []
        if recent:
            worked: list[str] = []
            cautions: list[str] = []
            for item in recent:
                kind = str(item.get("kind") or "")
                surface = str(item.get("surface") or "unknown")
                nid = str(item.get("node_id") or "")
                lesson = str(item.get("lesson") or item.get("rationale") or "").strip()
                directive = str(item.get("next_directive") or "").strip()
                if not lesson:
                    continue
                line = f"- [{nid} | {kind} | {surface}] {lesson}"
                if directive:
                    line += f" -> Next: {directive}"
                if kind == "promoted":
                    worked.append(line)
                else:
                    cautions.append(line)
            if worked:
                sections.append("### What Worked Across Population\n" + "\n".join(worked[-6:]))
            if cautions:
                sections.append("### Regressions, Rejections & Anti-Patterns\n" + "\n".join(cautions[-8:]))
        if not sections:
            return ""
        return "## Collective Knowledge (Shared Population Memory K_g)\n\n" + "\n\n".join(sections)

    def child_count(self, node_id: str) -> int:
        return sum(1 for node in self.nodes.values() if node.parent_id == node_id)

    def lineage_depth(self, node_id: str) -> int:
        depth = 0
        seen: set[str] = set()
        current = self.nodes.get(node_id)
        while current is not None and current.parent_id and current.node_id not in seen:
            seen.add(current.node_id)
            depth += 1
            current = self.nodes.get(current.parent_id)
        return depth

    def lineage_nodes(self, node_id: str) -> list[DarwinXNode]:
        """Return ordered lineage from root to node_id."""
        chain: list[DarwinXNode] = []
        seen: set[str] = set()
        current = self.nodes.get(node_id)
        while current is not None and current.node_id not in seen:
            seen.add(current.node_id)
            chain.append(current)
            current = self.nodes.get(current.parent_id) if current.parent_id else None
        chain.reverse()
        return chain

    def consecutive_additive_count(self, node_id: str) -> int:
        """Count accepted ADDITIVE nodes since the last CONSOLIDATE/PRUNE/ROOT along the lineage."""
        count = 0
        seen: set[str] = set()
        current = self.nodes.get(node_id)
        while current is not None and current.node_id not in seen:
            seen.add(current.node_id)
            if current.variant_kind in ("CONSOLIDATE", "PRUNE", "ROOT"):
                break
            if current.variant_kind == "ADDITIVE" and current.status == "completed":
                count += 1
            current = self.nodes.get(current.parent_id) if current.parent_id else None
        return count

    def ancestor_ids(self, node_id: str) -> set[str]:
        ancestors: set[str] = set()
        queue: list[str] = []
        node = self.nodes.get(node_id)
        if node is None:
            return ancestors
        if node.parent_id:
            queue.append(node.parent_id)
        queue.extend(node.secondary_parent_ids)
        while queue:
            pid = queue.pop()
            if pid in ancestors:
                continue
            ancestors.add(pid)
            parent = self.nodes.get(pid)
            if parent is None:
                continue
            if parent.parent_id:
                queue.append(parent.parent_id)
            queue.extend(parent.secondary_parent_ids)
        return ancestors

    def steering_nodes(self) -> list[DarwinXNode]:
        """Steering set S: confirmed completed nodes (including root)."""
        nodes = [node for node in self.nodes.values() if node.status == "completed"]
        if not nodes and self.root_id and self.root_id in self.nodes:
            return [self.nodes[self.root_id]]
        return nodes

    def eligible_population(self) -> list[DarwinXNode]:
        """Population P eligible for broaden parent selection (completed + non-merge archived/no_change)."""
        eligible: list[DarwinXNode] = []
        for node in self.nodes.values():
            if node.status == "completed":
                eligible.append(node)
            elif node.status in ("archived", "no_change") and node.variant_kind != "MERGE":
                eligible.append(node)
        if not eligible and self.root_id and self.root_id in self.nodes:
            return [self.nodes[self.root_id]]
        return eligible

    def best_confirmed_node(self) -> DarwinXNode | None:
        """Highest-scoring confirmed node (excludes archived stepping stones and poisoned nodes)."""
        steering = self.steering_nodes()
        if not steering:
            return None
        steering.sort(
            key=lambda n: (
                -n.score,
                -n.cumulative_gain,
                -self._shrink_bonus(n),
                int(n.complexity.get("total_loc", 0)),
                n.created_step,
                n.node_id,
            )
        )
        return steering[0]

    def top_confirmed_nodes(self, limit: int) -> list[DarwinXNode]:
        """Return up to limit distinct-snapshot confirmed nodes ranked for Validation selection."""
        steering = self.steering_nodes()
        steering.sort(
            key=lambda n: (
                -n.score,
                -n.cumulative_gain,
                -self._shrink_bonus(n),
                int(n.complexity.get("total_loc", 0)),
                n.created_step,
                n.node_id,
            )
        )
        chosen: list[DarwinXNode] = []
        seen_snapshots: set[str] = set()
        for node in steering:
            if node.snapshot_id in seen_snapshots:
                continue
            seen_snapshots.add(node.snapshot_id)
            chosen.append(node)
            if len(chosen) >= max(1, limit):
                break
        return chosen

    @staticmethod
    def _shrink_bonus(node: DarwinXNode) -> int:
        if node.status == "completed" and node.variant_kind in ("CONSOLIDATE", "PRUNE") and abs(node.net_gain) <= 1e-9:
            return 1
        return 0

    def select_parent_mixed(
        self,
        *,
        step_key: str,
        broaden_prob: float,
        parent_deepest_p: float,
    ) -> tuple[DarwinXNode, str]:
        """Select parent via p* ~ (1-beta) argmax_S G(v) + beta Broaden(P) with optional deepest draw."""
        steering = self.steering_nodes()
        population = self.eligible_population()
        if parent_deepest_p > 0.0 and _hash_unit(f"{step_key}:deepest") < parent_deepest_p:
            ranked = sorted(
                population,
                key=lambda n: (
                    -self.lineage_depth(n.node_id),
                    -round(n.cumulative_gain, 6),
                    -self._shrink_bonus(n),
                    -round(n.score, 6),
                    _tiebreak(step_key, n.node_id),
                ),
            )
            return ranked[0], "deepest"

        if _hash_unit(f"{step_key}:broaden") < broaden_prob:
            ranked = sorted(
                population,
                key=lambda n: (
                    -round(n.cumulative_gain, 6),
                    -self._shrink_bonus(n),
                    -round(n.score, 6),
                    self.child_count(n.node_id),
                    _tiebreak(step_key, n.node_id),
                ),
            )
            return ranked[0], "broaden"

        ranked = sorted(
            steering,
            key=lambda n: (
                -round(n.cumulative_gain, 6),
                -self._shrink_bonus(n),
                -round(n.score, 6),
                _tiebreak(step_key, n.node_id),
            ),
        )
        return ranked[0], "exploit"

    def archive_cards(self) -> list[dict[str, Any]]:
        """Compact archive cards for llm_first parent selection."""
        cards: list[dict[str, Any]] = []
        for node in sorted(self.eligible_population(), key=lambda n: (n.created_step, n.node_id)):
            cards.append(
                {
                    "node_id": node.node_id,
                    "status": node.status,
                    "node_class": node.node_class,
                    "score": round(node.score, 4),
                    "cumulative_gain": round(node.cumulative_gain, 4),
                    "depth": self.lineage_depth(node.node_id),
                    "children": self.child_count(node.node_id),
                    "solved": len(node.solved_tasks),
                    "failed": len(node.failed_tasks),
                    "improved": len(node.improved_tasks),
                    "regressed": len(node.regressed_tasks),
                }
            )
        return cards

    def draw_variant_kind(self, parent_id: str, step_key: str, config: dict[str, Any]) -> str:
        """Select ADDITIVE, PRUNE, or CONSOLIDATE respecting scheduled compaction and depth gates."""
        depth = self.lineage_depth(parent_id)
        if config["consolidate_enabled"]:
            force_k = int(config["consolidate_force_k"])
            if force_k > 0 and self.consecutive_additive_count(parent_id) >= force_k:
                return "CONSOLIDATE"
            if config["consolidate_on_bloat"] and self.root_id in self.nodes and parent_id in self.nodes:
                root_node = self.nodes[self.root_id]
                parent_node = self.nodes[parent_id]
                root_loc = int(root_node.complexity.get("total_loc", 0))
                parent_loc = int(parent_node.complexity.get("total_loc", 0))
                if root_loc > 0 and parent_loc > int(root_loc * 1.25) and parent_node.score <= root_node.score + 1e-6:
                    return "CONSOLIDATE"

        if config["prune_enabled"] and depth >= int(config["prune_min_lineage"]):
            if _hash_unit(f"{step_key}:prune") < float(config["prune_rate"]):
                return "PRUNE"

        if config["consolidate_enabled"] and depth >= int(config["consolidate_min_lineage"]):
            rate = (
                float(config["consolidate_rate_late"])
                if depth >= int(config["consolidate_late_depth"])
                else float(config["consolidate_rate"])
            )
            if _hash_unit(f"{step_key}:consolidate") < rate:
                return "CONSOLIDATE"

        return "ADDITIVE"

    def claim_tasks(
        self,
        *,
        parent: DarwinXNode,
        all_train_tasks: tuple[str, ...],
        n_tasks: int,
        step_key: str,
        active_claims: set[str],
        cluster_claim: bool = False,
        custom_clusters: dict[str, list[str]] | None = None,
    ) -> tuple[list[str], str | None]:
        """Claim up to n_tasks prioritizing variance-band (partial) tasks, then failed tasks."""
        best = self.best_confirmed_node() or parent
        root = self.nodes.get(self.root_id) if self.root_id else None
        solved_now = set(parent.solved_tasks)

        ordered_pool: list[str] = []
        for source in (
            parent.partial_tasks,
            best.partial_tasks,
            parent.failed_tasks,
            best.failed_tasks,
            root.failed_tasks if root is not None else (),
        ):
            for task_id in source:
                if task_id in active_claims or task_id in solved_now:
                    continue
                if task_id not in ordered_pool and task_id in all_train_tasks:
                    ordered_pool.append(task_id)

        if not ordered_pool:
            # Fallback to any remaining non-solved Train task; never re-claim already-solved tasks as failures.
            ordered_pool = [t for t in all_train_tasks if t not in active_claims and t not in solved_now]

        if not ordered_pool:
            return [], None

        partial_set = set(parent.partial_tasks) | set(best.partial_tasks)

        def _coverage_sort(task_id: str) -> tuple[int, float, float, str]:
            stats = self.task_stats.get(task_id) or {}
            evals = int(stats.get("evals", 0))
            denom = max(1, evals)
            fragility = (float(stats.get("failures", 0)) + float(stats.get("regressions", 0))) / denom
            return (
                0 if task_id in partial_set else 1,
                float(evals),
                -fragility,
                _tiebreak(step_key, task_id),
            )

        ordered_pool.sort(key=_coverage_sort)
        chosen_cluster: str | None = None
        if cluster_claim and ordered_pool:
            grouped: dict[str, list[str]] = {}
            for task_id in ordered_pool:
                cname = task_cluster(task_id, custom_clusters)
                grouped.setdefault(cname, []).append(task_id)
            names = sorted(grouped)
            idx = int(hashlib.sha256(step_key.encode("utf-8")).hexdigest(), 16) % len(names)
            chosen_cluster = names[idx]
            ordered_pool = grouped.get(chosen_cluster, [])

        claimed = ordered_pool[: max(1, n_tasks)]
        return claimed, chosen_cluster

    @staticmethod
    def pick_guard_canaries(
        *,
        passing_tasks: list[str],
        claimed_tasks: list[str],
        guard_count: int,
        step_key: str,
        custom_clusters: dict[str, list[str]] | None = None,
    ) -> list[str]:
        """Hybrid canary picker: half targeted to claimed clusters, half domain-stratified."""
        if guard_count <= 0:
            return []
        claimed_set = set(claimed_tasks)
        candidates = [t for t in passing_tasks if t not in claimed_set]
        if not candidates:
            return []
        candidates.sort(key=lambda t: _tiebreak(f"{step_key}:canary", t))

        claimed_clusters = {task_cluster(t, custom_clusters) for t in claimed_tasks}
        targeted = [t for t in candidates if task_cluster(t, custom_clusters) in claimed_clusters]
        target_quota = min(len(targeted), max(1, guard_count // 2)) if targeted else 0
        picked = list(targeted[:target_quota])
        picked_set = set(picked)

        remaining = [t for t in candidates if t not in picked_set]
        buckets: dict[str, list[str]] = {}
        for task_id in remaining:
            buckets.setdefault(task_cluster(task_id, custom_clusters), []).append(task_id)
        bucket_names = sorted(buckets)
        while len(picked) < guard_count and any(buckets.values()):
            for name in bucket_names:
                items = buckets.get(name)
                if items:
                    picked.append(items.pop(0))
                    if len(picked) >= guard_count:
                        break
        return picked[:guard_count]

    @staticmethod
    def _merge_key(node_ids: list[str]) -> tuple[str, ...]:
        return tuple(sorted(node_ids))

    def mark_merge_attempted(self, node_ids: list[str]) -> None:
        key = list(self._merge_key(node_ids))
        if key not in self.attempted_merges:
            self.attempted_merges.append(key)

    def select_merge_group(self, *, max_parents: int = 2) -> tuple[DarwinXNode, list[DarwinXNode]] | None:
        """Select complementary non-ancestor parents (primary + 1..max_parents-1 secondaries)."""
        candidates: list[DarwinXNode] = []
        for node in self.nodes.values():
            if node.parent_id is not None and node.status in ("completed", "archived") and node.solved_tasks:
                candidates.append(node)
        if len(candidates) < 2:
            return None

        attempted = {tuple(sorted(pair)) for pair in self.attempted_merges}
        ancestors = {node.node_id: self.ancestor_ids(node.node_id) for node in candidates}

        best_pair: tuple[tuple[int, int, float, str], DarwinXNode, DarwinXNode] | None = None
        for idx, first in enumerate(candidates):
            solved_a = set(first.solved_tasks)
            next_idx = idx + 1
            for second in candidates[next_idx:]:
                if self._merge_key([first.node_id, second.node_id]) in attempted:
                    continue
                if first.node_id in ancestors.get(second.node_id, set()):
                    continue
                if second.node_id in ancestors.get(first.node_id, set()):
                    continue
                solved_b = set(second.solved_tasks)
                unique_a = solved_a - solved_b
                unique_b = solved_b - solved_a
                if not unique_a or not unique_b:
                    continue
                union_size = len(solved_a | solved_b)
                best_parent_solved = max(len(solved_a), len(solved_b))
                union_gain = union_size - best_parent_solved
                if first.score >= second.score:
                    primary, secondary = first, second
                else:
                    primary, secondary = second, first
                rank = (
                    union_gain,
                    min(len(unique_a), len(unique_b)),
                    primary.score + secondary.score,
                    f"{primary.node_id}:{secondary.node_id}",
                )
                if best_pair is None or rank > best_pair[0]:
                    best_pair = (rank, primary, secondary)

        if best_pair is None:
            return None

        primary = best_pair[1]
        secondaries = [best_pair[2]]
        union_solved = set(primary.solved_tasks) | set(secondaries[0].solved_tasks)
        used_ids = {primary.node_id, secondaries[0].node_id}

        while len(secondaries) + 1 < max(2, max_parents):
            best_extra: DarwinXNode | None = None
            best_gain = 0
            for cand in candidates:
                if cand.node_id in used_ids:
                    continue
                is_related = False
                cand_anc = ancestors.get(cand.node_id, set())
                for uid in used_ids:
                    if cand.node_id in ancestors.get(uid, set()) or uid in cand_anc:
                        is_related = True
                        break
                if is_related:
                    continue
                gain = len(set(cand.solved_tasks) - union_solved)
                if gain > best_gain:
                    best_gain = gain
                    best_extra = cand
            if best_extra is None or best_gain < 1:
                break
            candidate_group = [primary.node_id, *(s.node_id for s in secondaries), best_extra.node_id]
            if self._merge_key(candidate_group) in attempted:
                break
            secondaries.append(best_extra)
            union_solved |= set(best_extra.solved_tasks)
            used_ids.add(best_extra.node_id)

        return primary, secondaries
