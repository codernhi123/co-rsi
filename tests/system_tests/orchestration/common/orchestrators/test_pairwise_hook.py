# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional ``evaluation.pairwise`` port: one comparison per attempt, handed to ``decide_paired``."""

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.recipe import normalize_recipe
from corsi.substrate.metering.llm_meter import UsageRecorder
from tests.support.pairwise_gate import calls, paired_config
from tests.support.recipe import journal

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_pairwise_report_reaches_decide_paired_once_and_is_metered(recipe_config, tmp_path):
    recipe = normalize_recipe(paired_config(recipe_config), base_dir=tmp_path)
    assert recipe.config["evaluation"]["pairwise"]["config"] == dict(outcome="candidate_win")
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        assert run._kernel.config["pairwise"]["gate_method"] == "decide_paired"
        run_id = run.run_id
        compare = run._kernel.pairwise

        def stop_after_comparison(*args, **kwargs):
            compare(*args, **kwargs)
            raise InterruptedError("pairwise report committed before Gate")

        run._kernel.pairwise = stop_after_comparison
        with pytest.raises(InterruptedError, match="before Gate"):
            run.run()
        committed = run._kernel.journal.get("attempt-0:pairwise")
        assert committed["report"]["outcome"] == "candidate_win"
        assert run._kernel.journal.get("attempt-0:gate:start:0") is None
        assert run._kernel.journal.get("call:attempt-0:gate:terminal") is None
    before = calls(directory)
    (call,) = before
    with resume_run(directory) as run:
        result = run.run()
        gate_identity = run._kernel.journal.get("call:attempt-0:gate:identity")
        gate_input = decode(gate_identity["input"])
        assert gate_input["candidate_gate"] == call["context"]["candidate_gate"]
        assert gate_input["parent_gate"] == call["context"]["parent_gate"]
        assert gate_input["pairwise"] == committed["report"]
        (grading,) = [
            fact
            for fact in UsageRecorder(run._kernel.archive).facts()
            if fact["context"].get("evaluation_id") == "attempt-0:pairwise"
        ]
        assert grading["context"]["purpose"] == "grading_usage"
        assert grading["context"]["stage"] == "gate"
        assert grading["usage"]["input_tokens"] == grading["usage"]["output_tokens"] == 5
    terminal = result["attempts"][0]["terminal"]["event"]
    assert terminal["status"] == "promoted" and terminal["reason"].endswith(";pairwise=candidate_win")
    assert calls(directory) == before
    assert call["context"]["attempt_id"] == "attempt-0" and call["context"]["split"] == "val"
    assert call["parent"] != call["candidate"]
    # the evaluator sees the same Gate projections the Gate gets, so it can skip when L1 already decides
    assert {"metrics", "conditions"} <= set(call["context"]["candidate_gate"])
    assert call["context"]["parent_gate"]["split"] == "val"
    assert call["benchmark_config"]["log"].endswith("prepare.log")  # shares the benchmark's runtime
    assert journal(directory, run_id).get("attempt-0:pairwise") == committed
    assert result["usage"]["known_tokens"] == 70  # worker 60 + pairwise grading 10
    with resume_run(directory) as run:
        assert run.run() == result
    assert calls(directory) == before
