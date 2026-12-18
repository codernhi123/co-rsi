# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Default Recipe crosses real evaluation, mutation, metering and Gate."""

import json
from pathlib import Path

import pytest

from corsi.contracts.interfaces import OptimizeOperator
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.configuration import fields
from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder
from corsi.substrate.evaluation.evaluator import AdapterError
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.support.recipe_components import Target

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("local_component_checks")
def test_default_pipeline_records_model_usage_and_promotes_failure_scored_reports(recipe_config, tmp_path):
    recipe_config["target"]["adapter"] = {"module": __name__, "name": "FailureTarget"}
    recipe_config["evaluation"]["repetitions"] = 2
    directory = tmp_path / "run"
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    with create_run(recipe, run_dir=directory) as run:
        result = run.run()
        archive = run._kernel.archive
        from corsi.views.reporting import read_report

        assert read_report(run.directory)["train_batches"] == [
            dict(attempt_id="attempt-0", evaluation_id="attempt-0:train", source_run_id=run.run_id, valid=1)
        ]
        assert run._kernel.journal.get("attempt-0:pairwise") is None
    assert len(result["versions"]) == 2 and result["selected_version"] == result["versions"][-1]
    assert result["usage"]["known_tokens"] == 30
    evaluations = [
        (row["event"]["evaluation_id"], row["event"]["purpose"]) for row in archive.query(kind="evaluation_recorded")
    ]
    assert evaluations == [
        ("baseline", "val"),
        ("attempt-0:train", "train"),
        ("attempt-0:parent-val", "val"),
        ("attempt-0:candidate-val", "val"),
    ]
    target_log = directory / "target-calls.log"
    calls = target_log.read_text().splitlines()
    assert calls == ["val", "val", "train", "train", "val", "val", "val", "val"]
    report = EvaluationRecorder(archive).load("baseline")[-1]["report"]
    assert report["complete"] and report["coverage"] == 0.5
    assert report["failure_scored"] == 1
    child = EvaluationRecorder(archive).load("attempt-0:candidate-val")[-1]["report"]
    assert child["complete"] and child["coverage"] == 0
    assert child["failure_scored"] == child["planned"] == 2
    assert child["metrics"] == {"score": 0.0}
    assert result["attempts"][0]["terminal"]["event"]["status"] == "promoted"
    model_log = (tmp_path / "model.jsonl").read_text().splitlines()
    assert len(model_log) == 1
    artifacts = list((archive.directory / "executions").glob("*/artifacts/*.json"))
    named = {p.stem for p in artifacts if not p.stem.startswith("model-")}
    assert named == {"mutation-input", "mutation-response"}
    requests = [p for p in artifacts if p.stem.startswith("model-") and p.stem.endswith("-request")]
    responses = [p for p in artifacts if p.stem.startswith("model-") and p.stem.endswith("-response")]
    assert len(artifacts) == 4 and len(requests) == len(responses) == 1
    assert requests[0].stem.removesuffix("-request") == responses[0].stem.removesuffix("-response")
    assert json.loads(requests[0].read_text())["messages"] == json.loads(model_log[0])
    assert json.loads(responses[0].read_text())["content"]
    recorded = {ref["path"] for record in archive.history() for ref in record["event"].get("artifacts", [])}
    assert all(str(p.relative_to(archive.directory)) in recorded for p in requests + responses)
    with resume_run(directory) as resumed:
        assert resumed.run() == result
    assert target_log.read_text().splitlines() == calls
    assert (tmp_path / "model.jsonl").read_text().splitlines() == model_log


class InterruptedTrainTarget(Target):
    requires_usage = True

    def execute(self, snapshot_id, task, *, timeout):
        if task.split == "train" and (Path(self.runtime["directory"]) / "interrupt-train").exists():
            raise AdapterError("Train execution unavailable", fatal=True)
        result = super().execute(snapshot_id, task, timeout=timeout)
        result["token_usage"] = dict(
            provider="fixture", model="fixture", complete=True, call_count=1,
            usage=dict(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        )
        return result


@pytest.mark.usefixtures("local_component_checks")
def test_read_report_counts_recovered_train_after_resume(recipe_config, tmp_path):
    from corsi.views.reporting import read_report

    recipe_config["target"]["adapter"] = dict(module=__name__, name="InterruptedTrainTarget")
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        marker = directory / "interrupt-train"
        OrchestrationRuntime(run._kernel).save_state(key="plugin:rollout-reference", value={"round": 1})
        marker.touch()
        with pytest.raises(RuntimeError, match="facility failed"):
            run.run()
    assert read_report(directory)["train_batches"] == []
    marker.unlink()
    source = "attempt-0:train"
    destination = source + ":recovery:1"
    with resume_run(directory) as run:
        run.run(recover_train=(source, destination))
        run_id = run.run_id
    assert read_report(directory)["train_batches"] == [
        dict(attempt_id="attempt-0", evaluation_id=destination, source_run_id=run_id, valid=1)
    ]


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.parametrize("composite", [False, True], ids=["top-level", "composite-stage"])
def test_default_pipeline_records_manifest_rejection_as_no_change(recipe_config, tmp_path, composite):
    attempt = "attempt-0"
    if composite:
        recipe_config["orchestrator"].update(use="composite", config=dict(mode="sequence", stages=[dict(id="edit")]))
        attempt = "attempt-0-c0-edit"
    recipe_config["orchestrator"]["operators"]["optimize"] = {"module": __name__, "name": "DecliningOptimize"}
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        result = run.run()
        runtime = OrchestrationRuntime(run._kernel)
        terminal = run._kernel.archive.get(f"{attempt}:terminal")["event"]
        assert terminal["status"] == "no_change"
        assert terminal["reason"] == runtime.artifact(f"{attempt}:optimize", "optimize-no-change")["reason"]
        assert terminal["reason"] == "failure_evidence must be a list of nonempty strings"
        assert result["versions"] == [run.root_id]
        assert run._kernel.journal.get(f"{attempt}:filter:start:0") is None
    with resume_run(directory) as resumed:
        assert resumed.run() == result


class DecliningOptimize(OptimizeOperator):
    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def optimize(self, candidate, diagnosis, ctx):
        ctx.record("optimize-no-change", dict(reason="failure_evidence must be a list of nonempty strings"))


class FailureTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        with (directory / "target-calls.log").open("a") as stream:
            stream.write(task.split + "\n")
        store = SnapshotStore(directory, FileRules(lambda _: True, "test"), create=False)
        source = store.load(snapshot_id).files["solver.py"].content
        if task.repetition == 1 or b"# optimized" in source:
            raise AdapterError("offline facility unavailable", retryable=False)
        return dict(status="completed", output=0, elapsed=0.01)
