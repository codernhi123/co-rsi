# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ACE learning state. Online and offline modes do not share a checkpoint."""

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class AceCheckpoint(BaseCheckpoint):
    method = "ace"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots = [state["current"], state["best"]]
        if state.get("validated"):
            snapshots.append(state["validated"])
        evaluations = (
            (f"attempt-{index}-reflection-0:train",)
            if state.get("rollout_recorded", True)
            else ()
        )
        return SavedState(encode_state(state), tuple(snapshots), evaluations)

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    @staticmethod
    def plan_import(state, context):
        source_mode = context.source_config["orchestrator"]["config"]["mode"]
        if context.target_config["orchestrator"]["config"]["mode"] != source_mode:
            raise IncompatibleCheckpoint("ACE online and offline state differ. Select a candidate to change mode.")
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                "ace checkpoint includes scoring-dependent state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()

    @staticmethod
    def witness_id(completed_round):
        return f"attempt-{completed_round - 1}-reflection-0:train"

    @staticmethod
    def display(state):
        return dict(population=None, current_version=state.get("current"))


CHECKPOINT = AceCheckpoint()
