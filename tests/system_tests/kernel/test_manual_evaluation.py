# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Manual evaluations through the public Run API and its persistent history."""

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from tests.support.recipe_components import Target

pytestmark = [pytest.mark.usefixtures("local_component_checks"), pytest.mark.replay_e2e]


@pytest.mark.usefixtures("direct_evaluation")
def test_manual_evaluation_is_separate_from_optimizer_history(recipe_config, tmp_path):
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    with create_run(recipe, run_dir=tmp_path / "run") as run:
        history = run._kernel.archive.operator_history()
        manual = run.evaluate(run.root_id, "val", evaluation_id="before-run")
        assert manual["complete"]
        run._kernel.events.flush()
        calls = []
        for event in run._kernel.events.query_events():
            if event["kind"] != "evaluation_call_completed":
                continue
            if event["evaluation_id"] == "before-run":
                calls.append(event)
        assert {event["stage"] for event in calls} == {"execute", "grade"}
        assert all("attempt_id" not in event for event in calls)
        assert run._kernel.archive.operator_history() == history
        with pytest.raises(ValueError, match="formal primary metric"):
            run._kernel.version_summaries([run.root_id])
        with pytest.raises(ValueError, match="reserved"):
            run.evaluate(run.root_id, "val", evaluation_id="baseline")
        result = run.run()
        assert len(result["versions"]) == 2
        before = run._kernel.version_summaries(result["versions"])
        run.evaluate(run.root_id, "val", evaluation_id="after-run")
        assert run._kernel.version_summaries(result["versions"]) == before
        assert all(
            r["event"].get("evaluation_id") not in ("before-run", "after-run")
            for r in run._kernel.archive.operator_history()
        )
    assert read_report(tmp_path / "run")["usage"]["known_tokens"] == 30


@pytest.mark.usefixtures("direct_evaluation")
def test_completed_evaluation_survives_exhausted_deadline(recipe_config, tmp_path, monkeypatch):
    recipe_config["loop"]["max_attempts"] = 0
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    with create_run(recipe, run_dir=tmp_path / "run") as run:
        report = run.evaluate(run.root_id, "val", evaluation_id="once")
        monkeypatch.setattr("corsi.kernel.runtime.time.time", lambda: run._identity["deadline"] + 1)
        assert run.evaluate(run.root_id, "val", evaluation_id="once") == report
        assert run.evaluate(run.root_id, "val", evaluation_id="twice")["reason"] == "deadline"


@pytest.mark.usefixtures("direct_evaluation")
def test_manual_evaluation_after_run_updates_cumulative_usage(recipe_config, tmp_path):
    recipe_config["loop"]["max_attempts"] = 0
    recipe_config["target"]["adapter"] = dict(module=__name__, name="MeteredTarget")
    directory = tmp_path / "run"
    with create_run(normalize_recipe(recipe_config, base_dir=tmp_path), run_dir=directory) as run:
        final = run.run()
        before = read_report(directory)["usage"]["known_tokens"]
        assert before == 6
        run.evaluate(run.root_id, "val", evaluation_id="new-cost")
        assert run.run() == final
        assert read_report(directory)["usage"]["known_tokens"] == 12
        run.evaluate(run.root_id, "val", evaluation_id="new-cost")
        assert read_report(directory)["usage"]["known_tokens"] == 12


def test_manual_evaluation_restores_output_after_index_interruption(recipe_config, tmp_path, monkeypatch):
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder

    recipe_config["loop"]["max_attempts"] = 0
    directory = tmp_path / "run"
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    with create_run(recipe, run_dir=directory) as run:
        root = run.root_id
        original = EvaluationRecorder.__call__

        def interrupt(self, fact):
            original(self, fact)
            if fact["kind"] == "call" and fact["call"]["stage"] == "execute":
                raise SystemExit(79)

        with monkeypatch.context() as patch:
            patch.setattr(EvaluationRecorder, "__call__", interrupt)
            with pytest.raises(SystemExit):
                run.evaluate(root, "val", evaluation_id="resume-eval")
    with resume_run(directory) as run:
        result = run.evaluate(root, "val", evaluation_id="resume-eval")
        assert result["complete"]
        recorder = EvaluationRecorder(run._kernel.archive, invocation="manual")
        facts = recorder.load("resume-eval")
        assert sum(f["kind"] == "call" and f["call"]["stage"] == "execute" for f in facts) == 1
        assert run._kernel.archive.evaluation("resume-eval")["event"]["metadata"]["invocation"] == "manual"


class MeteredTarget(Target):
    metering = "external"

    def execute(self, snapshot_id, task, *, timeout):
        result = super().execute(snapshot_id, task, timeout=timeout)
        result["token_usage"] = dict(provider="test", model="offline", usage=dict(input_tokens=4, output_tokens=2))
        return result
