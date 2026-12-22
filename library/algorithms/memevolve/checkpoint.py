# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MemEvolve tournament state contains same-run candidate decisions."""

from corsi.checkpoint.algorithm import BaseCheckpoint
from corsi.checkpoint.contracts import IncompatibleCheckpoint


class MemEvolveCheckpoint(BaseCheckpoint):
    method = "memevolve"

    @staticmethod
    def plan_import(state, context):
        raise IncompatibleCheckpoint("MemEvolve round state requires the original run. Choose a candidate point.")


CHECKPOINT = MemEvolveCheckpoint()
