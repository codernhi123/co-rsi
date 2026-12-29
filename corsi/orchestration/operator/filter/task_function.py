# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Task-owned artifact checks invoked through the managed Filter interface."""

import inspect

from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision
from corsi.orchestration.operator._task_function import (
    bind_task_function,
    normalize_task_parameters,
    task_function_dependencies,
)
from corsi.substrate.configuration import fields


class TaskFunctionFilter(FilterOperator):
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
        self.function = bind_task_function(function, self.parameters, None, None, None, None, None)

    def check(self, parent, candidate, diff, rollout, ctx, *, benchmark_tool_receipts=()):
        kwargs = dict(self.parameters)
        if "benchmark_tool_receipts" in inspect.signature(self.function).parameters:
            kwargs["benchmark_tool_receipts"] = benchmark_tool_receipts
        result = self.function(parent, candidate, diff, rollout, ctx, **kwargs)
        if not isinstance(result, Decision):
            raise ValueError("Task Filter function must return Decision")
        return result

    def run(self, request, ctx):
        if type(self).check is not TaskFunctionFilter.check:
            return super().run(request, ctx)
        diff_obj = getattr(request, "diff", ())
        diff = getattr(diff_obj, "files", diff_obj)
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        receipts = getattr(request, "benchmark_tool_receipts", ())
        return self.check(request.parent, request.candidate, diff, report, ctx, benchmark_tool_receipts=receipts)
