# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillOpt epoch state stays bound to the method config that produced it."""

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class SkilloptCheckpoint(BaseCheckpoint):
    method = "skillopt"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots = [state["current"], state["best"]]
        if state.get("previous_epoch"):
            snapshots.append(state["previous_epoch"])
        evaluations = [ref for ref in (state.get("validation"), state.get("best_validation")) if ref is not None]
        return SavedState(encode_state(state), tuple(snapshots), tuple(evaluations))

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    @staticmethod
    def plan_import(state, context):
        if context.target_config["orchestrator"]["config"] != context.source_config["orchestrator"]["config"]:
            raise IncompatibleCheckpoint(
                "SkillOpt epoch state requires its original method config. Select a candidate to change it."
            )
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                "skillopt checkpoint includes scoring-dependent state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()

    @staticmethod
    def display(state):
        return dict(population=None, current_version=state.get("current"))


CHECKPOINT = SkilloptCheckpoint()
