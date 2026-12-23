# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Default search state: ordered versions and attempt history."""

from corsi.contracts.models import screened_versions
from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, SavedState


class DefaultCheckpoint(BaseCheckpoint):
    method = "default"
    readable_from = frozenset({"default", "multi_candidate"})
    screened_history = True
    attach_without_nodes = True

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots = list(state["versions"])
        snapshots.extend(screened_versions(state.get("history", ())))
        return SavedState(encode_state(state), tuple(snapshots), ())

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    @staticmethod
    def plan_import(state, context):
        pending = tuple(
            sid for sid in dict.fromkeys(state["versions"]) if sid not in context.valid_validation_scores
        )
        return ImportPlan(reevaluate=pending)


CHECKPOINT = DefaultCheckpoint()
