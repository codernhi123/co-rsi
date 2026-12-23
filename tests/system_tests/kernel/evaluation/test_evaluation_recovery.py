# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

from types import SimpleNamespace

import pytest

from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.evaluation.managed import ManagedEvaluation
from tests.support.benchmark import evaluation_prepared
from tests.support.evaluation import Benchmark, Target

pytestmark = pytest.mark.replay_e2e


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
    assert raised.value.wait == 0


@pytest.mark.parametrize("retryable,fatal,wait", [(True, False, 15), (False, True, 0), (False, False, 0)])
def test_managed_error_transport_preserves_recovery_facts(tmp_path, retryable, fatal, wait):
    from corsi.kernel.dispatch.worker import ProcessExecutor

    runner = ManagedEvaluation(
        ProcessExecutor(tmp_path / "executions"),
        dict(
            module=__name__,
            name="FailingTarget",
            config=dict(retryable=retryable, fatal=fatal, wait=wait),
        ),
        dict(
            module="tests.support.evaluation",
            name="Benchmark",
            prepared=evaluation_prepared(Benchmark, ()),
            runtime=dict(directory=str(tmp_path), run_id="run", root_id="snapshot"),
        ),
    )
    with pytest.raises(AdapterError, match="controlled failure") as raised:
        runner.run("execute", Task("task", "content", "test", {}), None, "snapshot", 30, "failure")
    error = raised.value
    assert (error.retryable, error.fatal) == (retryable, fatal)
    assert error.wait == wait
    assert error.facts == {"cause": "test", "attempted": True, "failure_kind": "AdapterError"}
    with pytest.raises(AdapterError, match="controlled failure") as recovered:
        runner.recover("failure")
    assert (recovered.value.retryable, recovered.value.fatal) == (retryable, fatal)
    assert recovered.value.wait == wait
    assert recovered.value.facts == error.facts


class FailingTarget(Target):
    """Importable error source for the real managed-call transport contract."""

    def __init__(self, *, retryable=False, fatal=False, wait=0):
        super().__init__()
        self.retryable, self.fatal = retryable, fatal
        self.wait = wait

    def execute(self, snapshot_id, task, *, timeout):
        raise AdapterError(
            "controlled failure",
            retryable=self.retryable,
            fatal=self.fatal,
            wait=self.wait,
            facts={"cause": "test", "attempted": True},
        )
