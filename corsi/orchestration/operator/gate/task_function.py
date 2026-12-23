# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Invoke a task-owned admission function through the ordinary managed Gate port."""

from corsi.contracts.interfaces import GateOperator
from corsi.contracts.models import Decision
from corsi.orchestration.operator._task_function import (
    bind_task_function,
    normalize_task_parameters,
    task_function_dependencies,
)
from corsi.substrate.configuration import fields


class TaskFunctionGate(GateOperator):
    retry_safe = True

    @classmethod
    def implementation_dependencies(cls, config):
        return task_function_dependencies(config)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = fields(config, {"parameters": {}}, ("function",))
        normalize_task_parameters(value, base_dir)
        cls(**value)
        return value

    def __init__(self, function, parameters=None):
        self.parameters = {} if parameters is None else parameters
        self.function = bind_task_function(function, self.parameters, None, None, pairwise=None, ctx=None)

    def decide(self, candidate_val, parent_val, ctx):
        return self.decide_paired(candidate_val, parent_val, None, ctx)

    def decide_paired(self, candidate_val, parent_val, pairwise, ctx):
        # Exceptions propagate as managed Gate failures; they never promote a candidate.
        result = self.function(candidate_val, parent_val, pairwise=pairwise, ctx=ctx, **self.parameters)
        if not isinstance(result, Decision):
            raise ValueError("Task Gate function must return Decision")
        return result
