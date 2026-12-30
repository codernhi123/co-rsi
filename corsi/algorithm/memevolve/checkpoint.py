# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MemEvolve tournament state contains same-run candidate decisions."""

from __future__ import annotations

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint
from corsi.kernel.checkpoint.contracts import IncompatibleCheckpoint


class MemEvolveCheckpoint(BaseCheckpoint):
    """Tournament round checkpoint supporting same-run resume and candidate-point branching."""

    method = "memevolve"

    @staticmethod
    def plan_import(state, context):
        raise IncompatibleCheckpoint("MemEvolve round state requires the original run. Choose a candidate point.")

    @staticmethod
    def display(state):
        return {
            "current": state.get("current"),
            "best_val_score": state.get("best_val_score"),
            "systems_explored": len(state.get("existing_systems") or ()),
            "rounds_completed": len(state.get("round_history") or ()),
        }


CHECKPOINT = MemEvolveCheckpoint()
