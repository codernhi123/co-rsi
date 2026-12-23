# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillAdam round state contains same-run candidate decisions."""

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint
from corsi.kernel.checkpoint.contracts import IncompatibleCheckpoint


class SkillAdamCheckpoint(BaseCheckpoint):
    method = "skilladam"

    @staticmethod
    def plan_import(state, context):
        raise IncompatibleCheckpoint("SkillAdam round state requires the original run. Choose a candidate point.")


CHECKPOINT = SkillAdamCheckpoint()
