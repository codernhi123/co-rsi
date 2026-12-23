# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA-inspired diagnosis stage, not a full search algorithm."""

import json
from dataclasses import replace
from statistics import mean

from corsi.orchestration.operator.diagnose._method import MethodDiagnoser
from corsi.orchestration.operator.shared.evidence import bounded_evidence, public_task_evidence


class GEPAReflectionDiagnoser(MethodDiagnoser):
    implementation_dependencies = (bounded_evidence, public_task_evidence)
    train_only_context = True

    object_kind = "instruction"

    def prepare_input(self, parent, rollout, ctx):
        data = super().prepare_input(parent, rollout, ctx)
        encoded = ctx.config.get("population")
        if encoded is None:
            return data
        config = json.loads(encoded)
        metric = ctx.config["primary_metric"]
        groups = {}
        for item in rollout["items"]:
            groups.setdefault(item["task_id"], []).append(item["scores"][metric])
        perfect = set()
        if config["skip_perfect_score"]:
            perfect = {task_id for task_id, scores in groups.items() if mean(scores) == 1.0}
        kept = [item for item in rollout["items"] if item["task_id"] not in perfect]
        inputs = json.loads(ctx.config.get("train_inputs", "{}"))
        public = public_task_evidence(kept, inputs)
        evidence = bounded_evidence(
            public, config["max_evidence_chars"], marker="[truncated; full public evidence retained in Archive]"
        )
        data["rollout"] = dict(
            evaluation_id=rollout["evaluation_id"],
            items=[dict(task_id=i["task_id"]) for i in kept],
            evidence=evidence,
            evidence_truncated=len(json.dumps(public, ensure_ascii=False)) > config["max_evidence_chars"],
        )
        return data

    @staticmethod
    def finalize(result, data):
        if "evidence" not in data["rollout"]:
            return result
        return replace(
            result,
            summary=json.dumps(
                dict(analysis=result.summary, reflection_evidence=data["rollout"]),
                ensure_ascii=False,
            ),
        )

    method_instructions = """[GEPA: diagnose]
Reflect on the current parent's public training trajectories and feedback. Compare successes
with failures, identify instruction ambiguities or missing generalizable strategies, and separate
observations from uncertain causal explanations. Focus findings on optimization_object paths.
Do not invent reference answers, traces or task-specific solutions."""
