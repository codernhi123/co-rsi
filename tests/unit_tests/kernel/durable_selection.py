# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for durable concurrency on orthogonal primitives."""

from corsi.contracts.models import OperatorContext, SelectInput, VersionSummary
from corsi.contracts.validation import validate_selection


class SelectCallable:
    """Thin ReadOperator wrapper used by concurrency tests."""

    def __init__(self, validate=None):
        self._validate = validate

    def select(self, versions, history, ctx):
        from corsi.contracts.models import Selection

        return Selection(versions[0].snapshot_id)

    def run(self, request, ctx):
        res = self.select(request.versions, request.history, ctx)
        if self._validate is not None:
            return self._validate(res, request)
        return validate_selection(res, request.versions)


def items(runtime, root, directory, count=3):
    result = []
    for slot in range(count):
        attempt = f"attempt-{slot}"
        runtime.start(attempt)
        result.append(
            dict(
                attempt=attempt,
                request=SelectInput(versions=(VersionSummary(root.snapshot_id),)),
                config_override=dict(directory=str(directory), slot=slot),
                ctx=OperatorContext(call_id=attempt, config=dict(directory=str(directory), slot=slot)),
            )
        )
    return result
