# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from corsi.contracts.models import Selection
from corsi.orchestration.operator.select.greedy_best import GreedyBest


class ACECurrentSelector(GreedyBest):
    execution_mode = "in_process"

    def run(self, request, ctx):
        """Orthogonal current-head selection backed by RunState."""
        if ctx.state is None:
            return super().run(request, ctx)
        retained = ctx.state.records(tiers=("retained",))
        if not retained:
            raise ValueError("ACECurrentSelector requires at least one retained record")
        return Selection(retained[-1].snapshot_id)

    @staticmethod
    def select(versions, history, ctx):
        return Selection(versions[-1].snapshot_id)
