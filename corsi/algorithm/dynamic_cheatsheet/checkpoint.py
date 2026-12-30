# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dynamic Cheatsheet checkpoint preserving active snapshot, best validated snapshot, and eval IDs."""

from __future__ import annotations

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class DynamicCheatsheetCheckpoint(BaseCheckpoint):
    method = "dynamic_cheatsheet"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots: list[str] = []
        for key in ("current", "best"):
            snap = state.get(key)
            if isinstance(snap, str) and snap and snap not in snapshots:
                snapshots.append(snap)
        evaluations: list[str] = []
        for ref in state.get("eval_ids") or ():
            if isinstance(ref, str) and ref and ref not in evaluations:
                evaluations.append(ref)
        best_val = state.get("best_val_eval_id")
        if isinstance(best_val, str) and best_val and best_val not in evaluations:
            evaluations.append(best_val)
        return SavedState(encode_state(state), tuple(snapshots), tuple(evaluations))

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    def plan_import(self, state, context):
        if context.scoring_context_changed and state.get("best_val_score") is not None:
            raise IncompatibleCheckpoint(
                f"{self.method} checkpoint includes scoring-dependent validation selection state. "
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


CHECKPOINT = DynamicCheatsheetCheckpoint()
