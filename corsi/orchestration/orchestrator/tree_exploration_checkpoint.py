# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Tree exploration frontier. Scoring changes make the inherited frontier unusable."""

from corsi.kernel.checkpoint.algorithm import (
    BaseCheckpoint,
    decode_state,
    encode_state,
    history_snapshots,
    require_version,
)
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class TreeExplorationCheckpoint(BaseCheckpoint):
    method = "tree_exploration"
    lineage = "tree"
    filter_experiences = True

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots = list(state.get("versions") or ())
        snapshots.extend(history_snapshots(state.get("history", ())))
        if state.get("current"):
            snapshots.append(state["current"])
        return SavedState(encode_state(state), tuple(snapshots), ())

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    @staticmethod
    def plan_import(state, context):
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                "tree_exploration checkpoint includes scoring-dependent state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()


CHECKPOINT = TreeExplorationCheckpoint()
