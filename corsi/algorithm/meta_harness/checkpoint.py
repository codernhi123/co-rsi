# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Meta-Harness keeps the train evaluation recorded for each archive node."""

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class MetaHarnessCheckpoint(BaseCheckpoint):
    method = "meta_harness"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots = list(state.get("versions") or ())
        snapshots.extend(node["snapshot_id"] for node in state.get("archive", ()) if node.get("snapshot_id"))
        evaluations = []
        for node in state.get("archive", ()):
            eval_id = node.get("train_eval_id")
            if eval_id is not None:
                evaluations.append(eval_id)
        return SavedState(encode_state(state), tuple(snapshots), tuple(evaluations))

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    @staticmethod
    def plan_import(state, context):
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                "meta_harness checkpoint includes scoring-dependent state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()


CHECKPOINT = MetaHarnessCheckpoint()
