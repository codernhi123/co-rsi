# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""TextGrad keeps current/best snapshots, validation references, and optimizer memory."""

from __future__ import annotations

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class TextGradCheckpoint(BaseCheckpoint):
    method = "textgrad"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots: list[str] = []
        for key in ("current", "best", "validated"):
            snap = state.get(key)
            if isinstance(snap, str) and snap and snap not in snapshots:
                snapshots.append(snap)
        evaluations: list[str] = []
        for ref in state.get("eval_ids") or ():
            if isinstance(ref, str) and ref and ref not in evaluations:
                evaluations.append(ref)
        for key in ("current_validation", "best_validation"):
            ref = state.get(key)
            if isinstance(ref, str) and ref and ref not in evaluations:
                evaluations.append(ref)
        return SavedState(encode_state(state), tuple(snapshots), tuple(evaluations))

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
        population: list[str] = []
        for key in ("current", "best"):
            snap = state.get(key)
            if isinstance(snap, str) and snap and snap not in population:
                population.append(snap)
        return dict(population=population, current_version=state.get("current"))


CHECKPOINT = TextGradCheckpoint()
