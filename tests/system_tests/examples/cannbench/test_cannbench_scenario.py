# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Production CANNBench brief Target and grading, with external commands replaced."""

import hashlib
import json
import os
import shlex
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import load_recipe
from corsi.orchestration.registry import builtin_registry
from corsi.report.reporting import read_report
from tests.support.cannforge import write_fake_cannforge
from tests.support.paths import PROJECT
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import make_dataset

pytestmark = [
    pytest.mark.skipif(
    os.name != "posix", reason="Formal execution requires the POSIX process owner"
),
    pytest.mark.replay_e2e,
]

BRIEF_CASE = PROJECT / "examples/cannbench"


def prepare_recipe(tmp_path, scenario):
    dataset = make_dataset(tmp_path / "data")
    rsi_root = tmp_path / "rsi"
    node = write_fake_cannforge(rsi_root)
    source = BRIEF_CASE / "seed"
    config = yaml.safe_load((BRIEF_CASE / "recipe.yaml").read_bytes())
    config["target"]["source"] = str(source)
    config["target"]["adapter"]["config"].update(
        dataset_root=str(dataset), rsi_root=str(rsi_root), node=str(node), timeout=20,
    )
    config["worker"] = None
    config["loop"].update(max_attempts=0, stage_timeout=120, max_retries=0, total_timeout=120)
    benchmark = config["evaluation"]["benchmark"]["config"]
    command = shlex.join([
        sys.executable, str(Path(__file__).with_name("validation_machine.py").resolve()),
        "--scenario", scenario, "--brief", str(source / "brief.md"),
    ]) + ' --project "{project}" --task-dir "{task_dir}" --operator "{operator}" --reports "{reports}"'
    benchmark.update(
        dataset_root=str(dataset), levels=[1], train=0, val=2, test=1,
        eval=dict(kind="local", command=command, cwd=str(dataset), timeout=20),
    )
    if scenario != "valid":
        benchmark.update(operators=["level1/exp"], val=1, test=0)
    config["evaluation"].update(execution_timeout=40, grading_timeout=20, total_timeout=90)
    config["evaluation"]["recovery"]["max_retries"] = 0
    registry = builtin_registry()
    for stage, binding in config["orchestrator"]["operators"].items():
        entry = registry.resolve(stage, binding["use"])
        assert entry.module.startswith("corsi.orchestration.operator.")
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text(yaml.safe_dump(config), encoding="utf-8")
    return load_recipe(recipe)


def committed_evaluation(directory):
    events = [
        json.loads(line)["event"]
        for line in (directory / "archive.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    event, = (item for item in events if item["kind"] == "evaluation_recorded")
    assert event["evaluation_id"] == "baseline"
    report_path = event["metadata"]["report_path"]
    assert report_path in {artifact["path"] for artifact in event["artifacts"]}
    return event, json.loads((directory / report_path).read_bytes())["report"]


def checked_artifact(directory, reference):
    path = directory / reference["path"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == reference["sha256"]
    return path


def test_brief_baseline_scores_archived_operator_projects_and_resumes(tmp_path):
    directory = tmp_path / "run"
    recipe = prepare_recipe(tmp_path, "valid")
    with create_run(recipe, run_dir=directory) as run:
        root_id = run.root_id
        result = run.run()
    assert result["reason"] == "attempt_limit"
    assert result["selected_version"] == root_id

    evaluation, report = committed_evaluation(directory)
    assert evaluation["snapshot"]["snapshot_id"] == root_id
    assert evaluation["purpose"] == "val"
    conditions = evaluation["conditions"]
    assert conditions["grader_id"].startswith("cannbench:")
    assert conditions["split"] == "val"
    assert conditions["task_ids"] == ["level1/exp", "level1/swi_glu"]
    assert report["valid"] == 2 and report["errors"] == 0
    assert evaluation["metrics"] == report["metrics"] == {"correct": 0.875, "score": 94.375}
    rendered, = read_report(directory)["evaluations"]
    assert rendered["metrics"] == evaluation["metrics"]

    scores = {"level1/exp": (0.75, 137.25), "level1/swi_glu": (1.0, 51.5)}
    brief = (BRIEF_CASE / "seed/brief.md").read_bytes()
    for item in report["items"]:
        executed, graded = item["calls"]
        assert (executed["stage"], graded["stage"]) == ("execute", "grade")
        assert executed["execution"] and graded["execution"]
        task = executed["result"]["output"]
        receipt = executed["result"]["score_receipt"]
        assert receipt["snapshot_id"] == root_id
        assert receipt["task_id"] == item["task_id"]
        assert receipt["artifacts"] == graded["result"]["artifacts"]
        project = task["project"]
        assert project in executed["result"]["artifacts"]
        assert project in graded["result"]["artifacts"]
        target_evidence = json.loads(checked_artifact(directory, task["evidence"]).read_bytes())
        assert target_evidence["project"] == project
        assert target_evidence["task_id"] == item["task_id"]
        assert target_evidence["experiment_id"] == "exp-1"
        with tarfile.open(checked_artifact(directory, project)) as bundle:
            readme = bundle.extractfile("README.md")
            assert readme is not None and readme.read() == brief
        report_ref, = [
            ref for ref in graded["result"]["artifacts"]
            if ref != project and not ref["path"].endswith("-execution.json")
        ]
        official = json.loads(checked_artifact(directory, report_ref).read_bytes())
        assert official["operators"][0]["rel_path"] == item["task_id"]
        correct, score = scores[item["task_id"]]
        assert official["overall_score"] == score
        assert item["score_source"] == "graded"
        assert item["scores"] == {"correct": correct, "score": score}

    bundles = set((directory / "target-outputs").glob("*.tar.gz"))
    measurements = set((directory / "grading-workspaces").iterdir())
    assert len(bundles) == len(measurements) == 2
    with resume_run(directory) as resumed:
        assert resumed.run() == result
    assert committed_evaluation(directory) == (evaluation, report)
    assert set((directory / "target-outputs").glob("*.tar.gz")) == bundles
    assert set((directory / "grading-workspaces").iterdir()) == measurements


@pytest.mark.parametrize(
    ("scenario", "message", "retryable", "fatal"),
    [
        ("incomplete", "requires a final performance report", True, False),
        ("wrong-operator", "belongs to a different operator", False, True),
    ],
)
def test_brief_baseline_rejects_unusable_or_unrelated_reports(
    tmp_path, scenario, message, retryable, fatal,
):
    directory = tmp_path / "run"
    with create_run(prepare_recipe(tmp_path, scenario), run_dir=directory) as run:
        if fatal:
            with pytest.raises(RuntimeError, match="Shared evaluation facility failed: baseline"):
                run.run()
        else:
            run.run()
    _, report = committed_evaluation(directory)
    assert report["valid"] == 0 and report["errors"] == 1
    item, = report["items"]
    assert item["score_source"] == "failure" and item["scores"] == {"correct": 0, "score": 0}
    executed, = item["calls"]
    assert executed["stage"] == "execute" and executed["execution"]
    assert message in executed["error"]
    assert executed["retryable"] is retryable and executed["fatal"] is fatal
    assert executed["result"] is None
    assert len(list((directory / "target-outputs").glob("*.tar.gz"))) == 1
