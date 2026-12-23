# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EvoPrompt keeps the active prompt population and every registry evaluation ID."""

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class EvoPromptCheckpoint(BaseCheckpoint):
    method = "evoprompt"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots = [sid for sid in [*state.get("population", ()), state.get("cur_best_id")] if sid]
        evaluations = [
            entry["eval_id"]
            for entry in (state.get("registry") or {}).values()
            if isinstance(entry, dict) and entry.get("eval_id") is not None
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
        population = [sid for sid in state.get("population", ()) if sid]
        return dict(population=population, current_version=state.get("cur_best_id"))


CHECKPOINT = EvoPromptCheckpoint()
