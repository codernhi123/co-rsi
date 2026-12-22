# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillAdam round state contains same-run candidate decisions."""

from corsi.checkpoint.algorithm import BaseCheckpoint
from corsi.checkpoint.contracts import IncompatibleCheckpoint


class SkillAdamCheckpoint(BaseCheckpoint):
    method = "skilladam"

    @staticmethod
    def plan_import(state, context):
        raise IncompatibleCheckpoint("SkillAdam round state requires the original run. Choose a candidate point.")


CHECKPOINT = SkillAdamCheckpoint()
