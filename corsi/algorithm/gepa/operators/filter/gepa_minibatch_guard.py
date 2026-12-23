# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA screening reuses the parent's reflection rollout and common report checks."""

import json

from corsi.orchestration.operator.filter.novelty_and_minibatch_guard import NoveltyAndMinibatchGuard
from corsi.orchestration.operator.filter.resource_guard import check_candidate_values
from corsi.substrate.configuration import fields


class GEPAMinibatchGuard(NoveltyAndMinibatchGuard):
    comparison_inputs = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def __init__(self):
        super().__init__(similarity_threshold=1, sample_size=3, min_gain=0, syntax_check=False)

    @staticmethod
    def _accept_improvement(improvement, ctx):
        criterion = json.loads(ctx.config["population"])["acceptance_criterion"]
        return improvement > 0 if criterion == "strict_improvement" else improvement >= 0

    def check(self, parent, candidate, diff, rollout, ctx):
        decision = check_candidate_values(ctx)
        if not decision.accepted:
            return decision
        if ctx.probe is None:
            raise ValueError("GEPA requires managed TrainProbe")
        batch = tuple(sorted(task[0] for task in rollout["conditions"]["tasks"]))
        reports = [rollout, ctx.probe.run(candidate.snapshot_id, batch)]
        return self._compare_reports(parent, candidate, reports, batch, ctx)
