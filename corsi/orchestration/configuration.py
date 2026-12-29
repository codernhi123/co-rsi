# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare the requirements declared by the selected orchestration entry."""

from copy import deepcopy
from dataclasses import dataclass

from corsi.contracts.recipe import orchestrator_ref

from .assembly import assemble, load


@dataclass(frozen=True)
class PreparedOrchestration:
    binding: object
    identity: dict
    per_task_scores: bool


def prepare(*, flow, operators, tasks, model, evaluation_options, implementation, execution=None):
    ref = orchestrator_ref(flow)
    config = deepcopy(flow.get("config", {}))
    entry = load(ref)
    prepare_fn = getattr(entry, "prepare", None)
    if callable(prepare_fn):
        config, identity, scores = prepare_fn(
            config,
            operators=operators,
            tasks=tasks,
            model=model,
            evaluation_options=evaluation_options,
            implementation=implementation,
        )
    else:
        identity, scores = {}, False
    binding = assemble(ref, config)
    if execution is not None:
        from .assembly import OrchestratorBinding
        from .execution import IndependentExecution, execution_options, normalize_execution

        if not ref.is_builtin or ref.use != "default":
            raise ValueError("Independent scheduling requires the default six-stage workflow")
        execution = normalize_execution(execution, frozen=True)
        binding = OrchestratorBinding(IndependentExecution(), execution_options(execution))
        identity["execution"] = execution
    return PreparedOrchestration(binding, identity, scores)
