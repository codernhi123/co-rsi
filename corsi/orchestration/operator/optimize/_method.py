# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Common object-constrained patch strategy for bundled optimization methods."""

import dataclasses

from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.llm_patch_mutator import LLMPatchMutator
from corsi.orchestration.operator.shared.optimization_object import (
    normalize_object,
    read_object,
    validate_patch,
)
from corsi.substrate.configuration import fields


class MethodMutator(LLMPatchMutator):
    object_kind = "instruction"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, dict(evidence_chars=12000), ("objective", "optimization_object"))
        cls(**result)
        return result

    def __init__(self, objective, optimization_object, evidence_chars=12000):
        super().__init__(objective, evidence_chars)
        self.optimization_object = normalize_object(optimization_object, self.object_kind)

    def prepare(self, candidate, diagnosis, ctx):
        for path in self.optimization_object["paths"]:
            if candidate.access(path) != "editable":
                raise InvalidOperatorOutput(f"Optimization object is not editable: {path}")
        read_object({p: candidate.read_bytes(p) for p in candidate.list_paths()}, self.optimization_object)
        if not diagnosis.findings:
            if ctx.record is not None:
                ctx.record("mutation-skipped", dict(reason="No grounded findings"))
            return False
        return True

    def extend_input(self, data, candidate, diagnosis, ctx):
        data.update(
            optimization_object=self.optimization_object,
            findings=[dataclasses.asdict(f) for f in diagnosis.findings],
        )
        return data

    def validate_operations(self, candidate, operations):
        validate_patch(candidate, self.optimization_object, operations)
