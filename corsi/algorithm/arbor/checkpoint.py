# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Arbor keeps the hypothesis tree and every evaluation named by that search."""

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class ArborCheckpoint(BaseCheckpoint):
    method = "arbor"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        tree = state.get("tree") or {}
        snapshots = []
        trunk = (tree.get("meta") or {}).get("trunk_snapshot_id")
        if trunk:
            snapshots.append(trunk)
        for node in (tree.get("nodes") or {}).values():
            if node.get("code_ref"):
                snapshots.append(node["code_ref"])
        evaluations = [ref for ref in state.get("eval_ids", ()) if ref is not None]
        return SavedState(encode_state(state), tuple(snapshots), tuple(evaluations))

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    @staticmethod
    def plan_import(state, context):
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                "arbor checkpoint includes scoring-dependent state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()

    @staticmethod
    def display(state):
        tree = state.get("tree") or {}
        population = [node["code_ref"] for node in (tree.get("nodes") or {}).values() if node.get("code_ref")]
        return dict(population=population, current_version=(tree.get("meta") or {}).get("trunk_snapshot_id"))


CHECKPOINT = ArborCheckpoint()
