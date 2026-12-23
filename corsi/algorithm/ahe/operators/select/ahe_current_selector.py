# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from corsi.contracts.models import Selection
from corsi.orchestration.operator.select.greedy_best import GreedyBest


class AHECurrentSelector(GreedyBest):
    @staticmethod
    def select(versions, history, ctx):
        return Selection(versions[-1].snapshot_id)
