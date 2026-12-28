# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resume OPRO across durable proposal, Filter and Train result boundaries."""

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from tests.system_tests.algorithm.opro.opro_recipe import Benchmark, opro_recipe

pytestmark = [pytest.mark.usefixtures("direct_evaluation"), pytest.mark.replay_e2e]


def test_opro_resume_reuses_model_filter_and_train_evidence(recipe_config, tmp_path):
    config = opro_recipe(recipe_config, tmp_path)
    config["evaluation"]["benchmark"].update(module=__name__, name="RecordingBenchmark")
    config["loop"]["max_attempts"] = 1
    config["orchestrator"]["config"]["candidate_count"] = 2
    directory = tmp_path / "run"

    candidate = "attempt-0-candidate-0"
    model_log = tmp_path / "model.jsonl"
    target_log = directory / "target-calls.jsonl"
    grade_log = directory / "grade-calls.log"
    recipe = normalize_recipe(config, base_dir=tmp_path)

    def interrupt_at(boundary):
        def interrupt(label):
            if label == boundary:
                raise InterruptedError(boundary)

        return interrupt

    opening = create_run(recipe, run_dir=directory)
    boundaries = (("optimize:committed", False, False), ("opro:filtered", True, False), ("opro:scored", True, True))
    for boundary, screened, scored in boundaries:  # test-lint: allow-loop (sequential crash-resume chain on one run dir)
        with opening as run:
            initial = run.root_id
            kernel = run._kernel
            kernel.checkpoint = interrupt_at(boundary)
            with pytest.raises(InterruptedError, match=boundary):
                run.run()
            proposal = kernel.journal.get(f"{candidate}:optimize")
            assert proposal is not None
            assert (kernel.journal.get(f"opro:{candidate}:screened") is not None) is screened
            assert (kernel.archive.evaluation(f"{candidate}:candidate-train") is not None) is scored
            if screened:
                filter_execution = kernel.journal.get(f"{candidate}:filter")
                assert filter_execution is not None
                assert kernel.journal.get(f"{candidate}:filter:start:1") is None
            assert (kernel.archive.get(f"{candidate}:terminal") is not None) is scored
        messages = model_log.read_bytes()
        if not screened:
            original_message = messages
        assert messages == original_message and len(messages.splitlines()) == 1
        assert len(target_log.read_bytes().splitlines()) == (2 if scored else 1)
        assert grade_log.read_text().splitlines() == ["train"] * (2 if scored else 1)
        opening = resume_run(directory)

    saved = read_report(directory)["evaluations"]
    graded = grade_log.read_bytes()
    with resume_run(directory) as run:
        result = run.run()
        assert result["selected_version"] == initial
        assert result["selected_evaluation"]["evaluation_id"] == "opro:initial-train"
        assert run.candidates()[-1]["status"] == "rejected_filter"
    assert model_log.read_bytes().startswith(original_message)
    assert len(model_log.read_bytes().splitlines()) == 2
    assert grade_log.read_bytes() == graded, "Resume graded a saved Train item again"
    assert len(target_log.read_bytes().splitlines()) == 2
    after = read_report(directory)
    assert after["usage"]["known_tokens"] == 60
    assert after["evaluations"] == saved
    assert len(after["evaluations"]) == 2


class RecordingBenchmark(Benchmark):
    @classmethod
    def create(cls, prepared, context):
        benchmark = super().create(prepared, context)
        benchmark.grade_log = context.directory / "grade-calls.log"
        return benchmark

    def grade(self, task, output, *, timeout):
        with self.grade_log.open("a", encoding="utf-8") as log:
            print(task.task_id, file=log)
        return super().grade(task, output, timeout=timeout)


def test_opro_uses_complete_candidate_train_report_when_budget_stops(recipe_config, tmp_path):
    config = opro_recipe(recipe_config, tmp_path)
    config["worker"]["client"]["config"] = {"proposal_start": 2}
    config["orchestrator"]["config"]["candidate_count"] = 2
    directory = tmp_path / "run"
    evaluation_id = "attempt-0-candidate-0:candidate-train"
    with create_run(normalize_recipe(config, base_dir=tmp_path), run_dir=directory) as run:
        kernel = run._kernel
        stop = kernel._stop

        def stop_after_measurement():
            return "budget_exhausted" if kernel.archive.evaluation(evaluation_id) else stop()

        kernel._stop = stop_after_measurement
        result = run.run()
        assert result["reason"] == "budget_exhausted"
        assert result["selected_evaluation"]["evaluation_id"] == evaluation_id
        assert result["attempts"][0]["terminal"]["event"]["status"] == "evaluated"
        assert result["selected_version"] != run.root_id
    with resume_run(directory) as resumed:
        assert resumed.run() == result
    assert len((tmp_path / "model.jsonl").read_bytes().splitlines()) == 1
