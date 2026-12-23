# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Propose one complete UTF-8 text collection against the frozen base."""

import json

from corsi.algorithm.opro.config import TEXT_PLAN
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.skill_patch import document
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.substrate.configuration import fields, text

PROMPT = """Propose improved reusable texts for the given objective and Train metric.
The history contains comparable archive scores ordered from worst to best.
Use the public examples to reason about reusable strategies. Do not memorize answers.
Return a JSON object mapping every path in baseline_texts to its complete replacement
text. Keep paths that need no change, with their original contents. Do not add paths."""


class OPROTextOptimizer(OptimizeOperator):
    required_capabilities = ("model",)
    required_plan_format = TEXT_PLAN
    metering = "gateway"
    retry_safe = True
    train_only_context = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {}, ("objective",))
        text(result["objective"], "objective")
        return result

    def __init__(self, objective):
        self.objective = objective

    def optimize(self, candidate, diagnosis, ctx):
        try:
            data = json.loads(diagnosis.summary)
            original = data["baseline_texts"]
            if not isinstance(original, dict) or not original:
                raise ValueError("Expected the frozen text collection")
        except (ValueError, TypeError, KeyError) as exc:
            raise InvalidOperatorOutput("OPRO requires a text history diagnosis") from exc
        raw = invoke(ctx, "opro-text", PROMPT, dict(data, objective=self.objective))
        try:
            texts = document(raw)
            if texts.keys() != original.keys():
                raise ValueError("Return the complete text collection at its original paths")
            if any(not isinstance(value, str) or "\0" in value for value in texts.values()):
                raise ValueError("Every replacement must be UTF-8 text")
            replacements = {path: value.encode("utf-8") for path, value in texts.items()}
        except (ValueError, TypeError) as exc:
            raise InvalidOperatorOutput(str(exc)) from exc
        for path, content in replacements.items():
            if candidate.read_bytes(path) != content:
                candidate.write_bytes(path, content)
