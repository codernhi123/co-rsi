# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MIPROv2 checkpoint preserving candidate pool, TPE observations, and validation references."""

from __future__ import annotations

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class MIPROv2Checkpoint(BaseCheckpoint):
    method = "miprov2"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots: list[str] = []
        for snap in state.get("retained") or ():
            if isinstance(snap, str) and snap and snap not in snapshots:
                snapshots.append(snap)
        best = state.get("best_snapshot")
        if isinstance(best, str) and best and best not in snapshots:
            snapshots.append(best)

        evaluations: list[str] = []
        for ref in state.get("eval_ids") or ():
            if isinstance(ref, str) and ref and ref not in evaluations:
                evaluations.append(ref)
        full_val_evals = state.get("full_val_evals") or {}
        if isinstance(full_val_evals, dict):
            for entry in full_val_evals.values():
                if isinstance(entry, dict):
                    eval_id = entry.get("eval_id")
                    if isinstance(eval_id, str) and eval_id and eval_id not in evaluations:
                        evaluations.append(eval_id)
        best_eval = state.get("best_val_eval_id")
        if isinstance(best_eval, str) and best_eval and best_eval not in evaluations:
            evaluations.append(best_eval)

        return SavedState(encode_state(state), tuple(snapshots), tuple(evaluations))

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    def plan_import(self, state, context):
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                f"{self.method} checkpoint includes scoring-dependent TPE observations. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()

    @staticmethod
    def display(state):
        population: list[str] = []
        for snap in state.get("retained") or ():
            if isinstance(snap, str) and snap and snap not in population:
                population.append(snap)
        best = state.get("best_snapshot")
        if isinstance(best, str) and best and best not in population:
            population.append(best)
        return dict(population=population, current_version=best)


CHECKPOINT = MIPROv2Checkpoint()
