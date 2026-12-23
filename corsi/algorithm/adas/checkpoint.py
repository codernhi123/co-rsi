# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ADAS keeps the architecture archive and each entry's training evaluation ID."""

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class AdasCheckpoint(BaseCheckpoint):
    method = "adas"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        archive = state.get("archive") or ()
        snapshots = [node["snapshot_id"] for node in archive if isinstance(node, dict) and node.get("snapshot_id")]
        evaluations = [
            node["train_eval_id"]
            for node in archive
            if isinstance(node, dict) and node.get("train_eval_id") is not None
        ]
        return SavedState(encode_state(state), tuple(dict.fromkeys(snapshots)), tuple(dict.fromkeys(evaluations)))

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    def plan_import(self, state, context):
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                f"{self.method} checkpoint includes scoring-dependent state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()

    @staticmethod
    def display(state):
        archive = state.get("archive") or ()
        population = [node["snapshot_id"] for node in archive if isinstance(node, dict) and node.get("snapshot_id")]
        return dict(population=population, current_version=None)


CHECKPOINT = AdasCheckpoint()
