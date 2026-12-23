# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Confirmed supervisor termination is distinct from an uncertain owner."""

from types import SimpleNamespace

import pytest

from corsi.kernel.evaluation.evaluator import AdapterError
from corsi.kernel.evaluation.managed import ManagedEvaluation


@pytest.mark.parametrize(
    "policy,reason,retryable",
    [(True, "timeout", True), (False, "timeout", False), (True, "cancelled", False)],
)
def test_confirmed_timeout_policy(policy, reason, retryable):
    runner = ManagedEvaluation.__new__(ManagedEvaluation)
    runner.target = SimpleNamespace(allow_failure_scores=policy)
    with pytest.raises(AdapterError) as raised:
        runner._value(dict(status="failed", reason=reason, execution=dict(termination_reason=reason)))
    assert raised.value.retryable is retryable
