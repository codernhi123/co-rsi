# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Trusted selection functions through the managed multi-parent Select port."""

import importlib
import inspect

from corsi.contracts.interfaces import SelectOperator
from corsi.contracts.validation import validate_selection
from corsi.substrate.configuration import fields, integer


class BatchFunctionSelector(SelectOperator):
    """Call function(versions, history, *, count, ctx, **parameters).

    Functions return ParentSelection, use only supplied public evidence, and
    must be deterministic and side-effect free except for ctx.record. Failures
    propagate; eligibility, count and bootstrap coverage are always validated.
    """

    multiple_parents = True
    retry_safe = True

    @classmethod
    def implementation_dependencies(cls, config):
        return (cls(**config).function,)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = fields(config, {"count": 4, "parameters": {}}, ("function",))
        cls(**value)
        return value

    def __init__(self, function, count=4, parameters=None):
        integer(count, "count", 1)
        if (
            not isinstance(function, dict)
            or set(function) != {"module", "name"}
            or any(
                not isinstance(v, str) or not v or not all(p.isidentifier() for p in v.split("."))
                for v in function.values()
            )
        ):
            raise ValueError("Select function requires module and name")
        self.function = importlib.import_module(function["module"])
        for part in function["name"].split("."):
            self.function = getattr(self.function, part)
        self.parameters = {} if parameters is None else parameters
        if not callable(self.function) or not isinstance(self.parameters, dict):
            raise ValueError("Select requires a callable function and mapping parameters")
        inspect.signature(self.function).bind((), (), count=count, ctx=None, **self.parameters)
        self.count = count

    def select(self, versions, history, ctx):
        result = self.function(versions, history, count=self.count, ctx=ctx, **self.parameters)
        validate_selection(result, versions, count=self.count)
        if getattr(ctx, "record", None):
            ctx.record(
                "parent-selection",
                dict(
                    selection=dict(parent_ids=result.parent_ids, reasons=result.reasons),
                    tree_revision=ctx.inputs.get("evolution_tree", {}).get("revision"),
                ),
            )
        return result
