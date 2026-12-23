# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI keeps retained module snapshots and recorded evaluation IDs."""

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class ModularRsiCheckpoint(BaseCheckpoint):
    method = "modular_rsi"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots = [sid for sid in state.get("retained_snapshots", ()) if sid]
        evaluations = [ref for ref in state.get("eval_ids", ()) if ref is not None]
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
        population = [sid for sid in state.get("retained_snapshots", ()) if sid]
        current = state.get("integrated_snapshot") or (population[-1] if population else None)
        return dict(population=population, current_version=current)


CHECKPOINT = ModularRsiCheckpoint()
