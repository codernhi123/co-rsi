# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public run entrypoints retain logs while formal records stay idempotent."""

import json
from pathlib import Path

import pytest

from corsi.kernel.dispatch.worker import RecoverableExecutionError
from corsi.kernel.runtime import implementation
from tests.unit_tests.kernel.runtime_scenarios import Operators, make_kernel

pytestmark = pytest.mark.replay_e2e


def test_retry_once_then_resume_preserves_results_and_execution_facts(tmp_path):
    kernel, root = make_kernel(tmp_path)
    kernel.operators["diagnose"].update(module=__name__, name="RetryOnceOperators")
    kernel.config["operators"]["diagnose"] = implementation(kernel.operators["diagnose"], "diagnose")
    first = kernel.run(root)
    calls = (tmp_path / "ops.log").read_text()
    assert calls.count("diagnose-failed") == 1
    assert len(first["versions"]) == 2
    records = kernel.archive.query()
    recovery = [record for record in records if "recovery:" in record["event"]["record_id"]]
    assert len(recovery) == 1
    count = len(records)
    assert kernel.run(root) == first
    assert (tmp_path / "ops.log").read_text() == calls
    assert len(kernel.archive.query()) == count
    events = [json.loads(line) for line in (tmp_path / "run/logs/runtime.log").read_text().splitlines()]
    assert any(event["event"] == "stage_retry" for event in events)
    assert sum(event["event"] == "run_entered" for event in events) == 2
    result_facts = [kernel.journal.get(f"attempt-0:diagnose:execution:{i}") for i in range(2)]
    assert all(fact and fact["execution"]["returncode"] == 0 for fact in result_facts)


class RetryOnceOperators(Operators):
    def diagnose(self, parent, rollout, ctx):
        marker = Path(str(self.log) + ".retried")
        if not marker.exists():
            marker.touch()
            self.record("diagnose-failed")
            raise RecoverableExecutionError("temporary logging test failure")
        return super().diagnose(parent, rollout, ctx)
