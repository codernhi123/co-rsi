# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Construct the next proposal input directly from archived Train results."""

import json
import random

from corsi.algorithm.opro.config import TEXT_PLAN
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
from corsi.orchestration.operator.shared.evidence import public_task_evidence
from corsi.substrate.configuration import fields, integer


class OPROHistoryDiagnoser(DiagnoseOperator):
    provided_plan_formats = (TEXT_PLAN,)
    retry_safe = True
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(history_limit=20, few_shot_size=3))
        integer(result["history_limit"], "history_limit", 1)
        integer(result["few_shot_size"], "few_shot_size", 0)
        return result

    def __init__(self, history_limit=20, few_shot_size=3):
        self.history_limit = history_limit
        self.few_shot_size = few_shot_size

    def diagnose(self, parent, rollout, ctx):
        direction = ctx.config["direction"]
        sign = 1 if direction == "maximize" else -1
        rows = ctx.inputs["scored_texts"]
        best = sorted(rows, key=lambda row: -sign * row["score"])[: self.history_limit]
        best.sort(key=lambda row: sign * row["score"])
        public_inputs = ctx.inputs["public_train_inputs"]
        task_ids = sorted(public_inputs)
        sampled = random.Random(ctx.config["seed"]).sample(task_ids, min(self.few_shot_size, len(task_ids)))
        examples = public_task_evidence(
            [item for item in rollout["items"] if item["task_id"] in sampled], public_inputs
        )
        for example in examples:
            for output in example["outputs"]:
                output.pop("trace", None)
        data = dict(
            primary_metric=ctx.config["primary_metric"],
            direction=direction,
            conditions_id=rollout["conditions_id"],
            baseline_texts=ctx.inputs["baseline_texts"],
            history=best,
            examples=examples,
        )
        return DiagnosisReport(parent.snapshot_id, json.dumps(data, ensure_ascii=False))
