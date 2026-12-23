# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated experience fallback and timeout recovery contracts."""

import json
import os

import pytest

from tests.unit_tests.orchestration.common.experience.history_pipeline import make

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Managed Kernel requires POSIX")


@pytest.mark.usefixtures("direct_evaluation")
def test_invalid_model_summary_falls_back_without_changing_terminal(tmp_path):
    kernel, root = make(tmp_path, "model", response="x" * 1001, max_attempts=1)
    before_summary = []

    def capture_terminal(boundary):
        if boundary == "experience:before":
            before_summary.append(kernel.archive.get("attempt-0:terminal"))

    kernel.checkpoint = capture_terminal
    kernel.run(root)
    (experience,) = kernel.archive.query(kind="experience_recorded")
    assert experience["event"]["experience"]["summary_source"] == "facts_only_fallback"
    (terminal,) = before_summary
    assert terminal["event"]["status"] == "rejected_gate"
    assert kernel.archive.query(kind="attempt_finished") == [terminal]
    assert len((tmp_path / "summary-model.jsonl").read_text().splitlines()) == 1


class SlowExperience:
    def summarize(self, evidence, ctx):
        import time

        time.sleep(30)


@pytest.mark.parametrize("mode", ["facts", "model"])
def test_timeout_preserves_failed_terminal_and_uses_factual_summary(tmp_path, mode):
    from corsi.kernel.state.experience import recover_history
    from tests.support.operator_pipeline import spec

    kernel, root = make(tmp_path, mode)
    kernel.experience = dict(kernel.experience, operator=spec(__name__, "SlowExperience"), timeout=0.2)
    kernel.journal.event("attempt-0:start", "attempt_started", attempt_id="attempt-0")
    kernel.record_terminal("attempt-0", "failed", "PRIVATE_DIAGNOSTIC", parent=root.snapshot_id)
    recover_history(kernel)
    row = kernel.archive.query(kind="experience_recorded")[0]["event"]["experience"]
    assert row["summary_source"] == "facts_only_fallback" and row["status"] == "failed"
    assert row["evaluations"] == []
    assert "PRIVATE_DIAGNOSTIC" not in json.dumps(row)
    if mode == "model":
        assert kernel.meter.summary(purpose="experience")["unknown_call_counts"] == 1
