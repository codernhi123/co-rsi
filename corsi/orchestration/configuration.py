# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare the requirements declared by the selected orchestration entry."""

from copy import deepcopy
from dataclasses import dataclass

from .assembly import assemble, load


@dataclass(frozen=True)
class PreparedOrchestration:
    binding: object
    identity: dict
    per_task_scores: bool


def prepare(*, flow, operators, tasks, model, evaluation_options, implementation, execution=None):
    use, config = flow["use"], deepcopy(flow["config"])
    config, identity, scores = load(use).prepare(
        config,
        operators=operators,
        tasks=tasks,
        model=model,
        evaluation_options=evaluation_options,
        implementation=implementation,
    )
    binding = assemble(use, config)
    if execution is not None:
        from .assembly import OrchestratorBinding
        from .execution import IndependentExecution, execution_options, normalize_execution

        if use != "default":
            raise ValueError("Independent scheduling requires the default six-stage workflow")
        execution = normalize_execution(execution, frozen=True)
        binding = OrchestratorBinding(IndependentExecution(), execution_options(execution))
        identity["execution"] = execution
    return PreparedOrchestration(binding, identity, scores)
