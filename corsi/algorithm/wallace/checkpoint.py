# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Checkpoint codec for Wallace RSI search state, snapshots, and evaluation receipts."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


def collect_wallace_snapshots(state: Mapping[str, Any]) -> tuple[str, ...]:
    """Collect every snapshot ID referenced by Wallace RSI search state in deterministic order."""
    seen: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and value and value not in seen:
            seen.append(value)

    tree = state.get("tree") if isinstance(state.get("tree"), Mapping) else {}
    nodes = tree.get("nodes")
    if isinstance(nodes, Mapping):
        for node in nodes.values():
            if isinstance(node, Mapping):
                _add(node.get("snapshot_id"))
    elif isinstance(nodes, list):
        for node in nodes:
            if isinstance(node, Mapping):
                _add(node.get("snapshot_id"))

    admitted = state.get("admitted_snapshots")
    if isinstance(admitted, Mapping):
        for snap_id in admitted:
            _add(snap_id)

    for attempt in (state.get("attempts") or {}).values():
        if isinstance(attempt, Mapping):
            _add(attempt.get("snapshot"))

    for batch in (state.get("batches") or {}).values():
        if isinstance(batch, Mapping):
            _add(batch.get("snapshot"))

    return tuple(seen)


def collect_wallace_live_snapshots(state: Mapping[str, Any]) -> tuple[str, ...]:
    """Collect only live placed node snapshots (excluding dead, filtered-out, and unfinished candidates)."""
    seen: list[str] = []
    tree = state.get("tree") if isinstance(state.get("tree"), Mapping) else {}
    nodes = tree.get("nodes")
    node_iter = nodes.values() if isinstance(nodes, Mapping) else (nodes if isinstance(nodes, list) else ())
    for node in node_iter:
        if not isinstance(node, Mapping) or node.get("dead", False):
            continue
        snap_id = node.get("snapshot_id")
        if isinstance(snap_id, str) and snap_id and snap_id not in seen:
            seen.append(snap_id)
    return tuple(seen)


def collect_wallace_evaluations(state: Mapping[str, Any]) -> tuple[str, ...]:
    """Collect every Train and Val evaluation ID referenced by Wallace RSI search state."""
    seen: list[str] = []

    def _add(value: Any) -> None:
        if isinstance(value, str) and value and value not in seen:
            seen.append(value)

    tree = state.get("tree") if isinstance(state.get("tree"), Mapping) else {}
    nodes = tree.get("nodes")
    node_iter = nodes.values() if isinstance(nodes, Mapping) else (nodes if isinstance(nodes, list) else ())
    for node in node_iter:
        if not isinstance(node, Mapping):
            continue
        observed = node.get("observed")
        if isinstance(observed, Mapping):
            for entry in observed.values():
                if not isinstance(entry, Mapping):
                    continue
                for eval_id in entry.get("evaluation_ids") or ():
                    _add(eval_id)
        evidence = node.get("evidence")
        if isinstance(evidence, Mapping):
            for entry in evidence.values():
                if not isinstance(entry, Mapping):
                    continue
                for bucket in ("observed", "effective"):
                    part = entry.get(bucket)
                    if isinstance(part, Mapping):
                        for eval_id in part.get("evaluation_ids") or ():
                            _add(eval_id)

    for eval_list in (state.get("held_out_eval_ids") or {}).values():
        if isinstance(eval_list, (list, tuple)):
            for eval_id in eval_list:
                _add(eval_id)

    for attempt in (state.get("attempts") or {}).values():
        if isinstance(attempt, Mapping):
            _add(attempt.get("ref"))

    for batch in (state.get("batches") or {}).values():
        if not isinstance(batch, Mapping):
            continue
        tasks_map = batch.get("tasks")
        if isinstance(tasks_map, Mapping):
            for row in tasks_map.values():
                if not isinstance(row, Mapping):
                    continue
                for episode in row.get("episodes") or ():
                    if isinstance(episode, (list, tuple)) and len(episode) >= 2:
                        _add(episode[1])

    for entry in state.get("digest_queue") or ():
        if isinstance(entry, Mapping):
            _add(entry.get("eval_id"))

    for inflight in (state.get("digest_in_flight") or {}).values():
        if isinstance(inflight, (list, tuple)):
            for entry in inflight:
                if isinstance(entry, Mapping):
                    _add(entry.get("eval_id"))

    return tuple(seen)


class WallaceCheckpoint(BaseCheckpoint):
    """Codec declaring Wallace RSI's search tree snapshots and evaluation receipts."""

    method = "wallace"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        _ = (index, baseline)
        snapshots = collect_wallace_snapshots(state)
        evaluations = collect_wallace_evaluations(state)
        return SavedState(encode_state(state), snapshots, evaluations)

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    def plan_import(self, state, context):
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                f"{self.method} checkpoint includes scoring-dependent state. "
                "Choose a candidate point to change evaluation conditions."
            )
        if isinstance(state, Mapping) and isinstance(state.get("tree"), Mapping):
            saved_gap = state["tree"].get("gap")
            target_cfg = getattr(context, "target_config", None)
            if isinstance(saved_gap, Mapping) and isinstance(target_cfg, Mapping):
                orch = target_cfg.get("orchestrator")
                orch_cfg = orch.get("config") if isinstance(orch, Mapping) else None
                if isinstance(orch_cfg, Mapping):
                    raw_gap = orch_cfg.get("gap", {})
                    if isinstance(raw_gap, Mapping):
                        from dataclasses import asdict

                        from .measurement import GapRules

                        expected_gap = asdict(GapRules(**dict(saved_gap)))
                        target_gap = asdict(GapRules(**dict(raw_gap)))
                        if target_gap != expected_gap:
                            raise IncompatibleCheckpoint(
                                "Wallace checkpoint gap rules differ from target orchestrator.config.gap. "
                                "Choose a candidate point to change gap/episode measurement rules."
                            )
        return ImportPlan()

    @staticmethod
    def display(state):
        live = list(collect_wallace_live_snapshots(state))
        return dict(population=live, current_version=live[0] if live else None)


CHECKPOINT = WallaceCheckpoint()
