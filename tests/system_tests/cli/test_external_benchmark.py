import json
import os
import shutil
import subprocess
import sys

import pytest
import yaml

from corsi.report.metrics import formatted_scores
from tests.support.paths import PROJECT

pytestmark = pytest.mark.replay_e2e


@pytest.fixture
def external_entry(tmp_path, recipe_config):
    fixture = PROJECT / "tests/fixtures/external_benchmark.py"
    shutil.copyfile(fixture, tmp_path / "external_benchmark.py")
    directory = tmp_path / "run"
    recipe = tmp_path / "recipe.yaml"
    recipe_config["target"]["adapter"] = dict(module="external_benchmark", name="ProbeTarget")
    recipe_config["evaluation"].update(
        benchmark=dict(module="external_benchmark", name="LatencyBenchmark", config={}),
        primary_metric="latency",
    )
    recipe_config["orchestrator"] = dict(use="evaluation", config={}, operators={})
    recipe_config["loop"]["max_attempts"] = 0

    def entry(*args, load_component=True):
        roots = [str(PROJECT)]
        cwd = tmp_path
        if load_component:
            roots.insert(0, str(tmp_path))
        else:
            cwd = tmp_path / "reader"
            cwd.mkdir(exist_ok=True)
        return subprocess.run(
            [sys.executable, "-m", "corsi", *map(str, args), "--output", str(directory), "--format", "json"],
            cwd=cwd,
            env=dict(os.environ, PYTHONPATH=os.pathsep.join(roots)),
            capture_output=True,
            text=True,
            timeout=45,
        )

    def prepare():
        recipe.write_text(yaml.safe_dump(recipe_config))
        return entry("prepare", "--recipe", recipe)

    return recipe_config, entry, prepare, directory


def result(response):
    assert response.returncode == 0, response.stderr + response.stdout
    return json.loads(response.stdout)


def test_external_benchmark_public_entry_and_archived_metric(external_entry):
    config, entry, prepare, directory = external_entry
    config["target"]["adapter"]["config"] = {"duration": 4}
    root = result(prepare())["root_id"]
    args = ("evaluate", "--snapshot", root, "--split", "val", "--evaluation-id", "probe")
    evaluation = result(entry(*args))
    assert evaluation["items"][0]["status"] == "graded"
    assert evaluation["metrics"] == {"latency": 3}
    assert evaluation["denominator"] == 1
    assert result(entry(*args)) == evaluation
    for stage in ("execute", "grade"):  # test-lint: allow-loop (checks execute and grade logs from one evaluation)
        assert (directory / f"external-{stage}.log").read_text().splitlines() == ["probe"]
    report = result(entry("report", load_component=False))
    assert report["complete_read"]
    (archived,) = report["evaluations"]
    assert archived["metrics"] == evaluation["metrics"]
    definition = archived["conditions"]["metrics"]["latency"]
    assert (definition["label"], definition["unit"], definition["direction"]) == (
        "Probe latency",
        "s",
        "minimize",
    )
    assert "3 s" in str(formatted_scores(archived))


@pytest.mark.parametrize("invalid", ["unknown", "duplicate"])
def test_external_benchmark_rejects_invalid_preparation(external_entry, invalid):
    config, _, prepare, directory = external_entry
    config["evaluation"]["benchmark"]["config"] = (
        {"unexpected": True} if invalid == "unknown" else {"invalid": "duplicate"}
    )
    response = prepare()
    assert response.returncode != 0
    diagnostic = (response.stdout + response.stderr).lower()
    if invalid == "unknown":
        assert "unexpected" in diagnostic and "unknown" in diagnostic
    else:
        assert "task ids must be unique" in diagnostic
    assert not list(directory.rglob("usage/*.json"))
    assert not list(directory.glob("evaluations/*/*.json"))


@pytest.mark.parametrize("invalid", ["missing", "nan"])
def test_external_benchmark_rejects_invalid_scores(external_entry, invalid):
    config, entry, prepare, _ = external_entry
    config["evaluation"]["benchmark"]["config"] = {"invalid": invalid}
    root = result(prepare())["root_id"]
    evaluation = result(entry("evaluate", "--snapshot", root, "--split", "val", "--evaluation-id", "invalid-score"))
    (item,) = evaluation["items"]
    assert item["status"] == "error" and item["score_source"] == "failure"
    assert evaluation["metrics"] == {"latency": 60}
    assert item["calls"][0]["error"] is None
    grade = item["calls"][-1]
    assert grade["stage"] == "grade" and grade["result"] is None
    if invalid == "missing":
        assert "metric" in grade["error"].lower()
    else:
        assert "invalid grade result" in grade["error"].lower()


def test_external_create_must_return_the_selected_class(external_entry):
    config, _, prepare, directory = external_entry
    config["evaluation"]["benchmark"]["config"] = {"invalid": "another_class"}
    response = prepare()
    assert response.returncode != 0
    assert "must return an instance of the selected Benchmark" in response.stderr
    assert not list(directory.glob("evaluations/*/*.json"))
