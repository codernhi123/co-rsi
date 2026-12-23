# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler checkpoint persistence for EvoDAG candidates, evaluations, and lessons."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class AutoSaddlerCheckpoint(BaseCheckpoint):
    method = "autosaddler"

    @staticmethod
    def dump(state: Mapping[str, Any], *, index: int = 0, baseline: str = "baseline") -> SavedState:
        del index, baseline
        snapshots: list[str] = []
        seed_snap = state.get("seed_snapshot_id")
        if isinstance(seed_snap, str) and seed_snap:
            snapshots.append(seed_snap)
        candidates = state.get("candidates") or {}
        if isinstance(candidates, Mapping):
            for cid in sorted(candidates):
                node = candidates.get(cid)
                if isinstance(node, Mapping):
                    snap = node.get("snapshot_id")
                    if isinstance(snap, str) and snap:
                        snapshots.append(snap)
        eval_ids = [ref for ref in (state.get("eval_ids") or ()) if isinstance(ref, str) and ref]
        return SavedState(
            encode_state(state),
            tuple(dict.fromkeys(snapshots)),
            tuple(dict.fromkeys(eval_ids)),
        )

    def load(self, payload: Any, version: int) -> Any:
        require_version(version, self.state_version)
        return decode_state(payload)

    def plan_import(self, state: Any, context: Any) -> ImportPlan:
        del state
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                f"{self.method} checkpoint includes scoring-dependent EvoDAG state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()

    @staticmethod
    def display(state: Mapping[str, Any]) -> dict[str, Any]:
        candidates = state.get("candidates") or {}
        accepted_snaps: list[str] = []
        for cid in state.get("accepted_candidate_ids") or ():
            node = candidates.get(cid) if isinstance(candidates, Mapping) else None
            if isinstance(node, Mapping) and node.get("snapshot_id"):
                accepted_snaps.append(str(node.get("snapshot_id")))
        last_cid = state.get("last_resulting_cid")
        last_node = candidates.get(last_cid) if isinstance(candidates, Mapping) and last_cid else None
        current = (
            str(last_node.get("snapshot_id"))
            if isinstance(last_node, Mapping) and last_node.get("snapshot_id")
            else (accepted_snaps[-1] if accepted_snaps else state.get("seed_snapshot_id"))
        )
        return dict(population=list(dict.fromkeys(accepted_snaps)), current_version=current)


CHECKPOINT = AutoSaddlerCheckpoint()
