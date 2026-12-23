# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generated Benchmark connects to the installed CLI and scoring contracts."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.rsi_lab import PLUGIN, load, write_json_fixture
from tests.support.rsi_lab import lab as lab

pytestmark = pytest.mark.replay_e2e


def test_dataset_import_packages_explicit_benchmark_and_grades(lab, monkeypatch):
    _, core, root = lab
    dataset = load("lab_dataset_test", PLUGIN / "tools/rsi_lab_dataset.py")
    project = PLUGIN.parents[1]
    workspace = root / "checkout"
    for part in ("corsi", "examples"):
        shutil.copytree(project / part, workspace / part, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(project / "pyproject.toml", workspace)
    source = root / "sums.json"
    answers = ["2", "4", "6"]
    source.write_text(json.dumps([{"question": f"{n}+{n}", "answer": answer} for n, answer in enumerate(answers, 1)]))
    job = core.lab_state_dir(workspace) / "dataset-imports" / ("d" * 32)
    job.mkdir(parents=True)
    slug = "fixture_sums"
    relative = (core.WORKSPACE_CONFIGS / "datasets" / slug / "baseline.yaml").as_posix()
    write_json_fixture(job / "status.json", dict(status="running", slug=slug, experiment=relative))

    def supply_mapping(job_root, port, *, action):
        write_json_fixture(
            job_root / "workspace/import-plan.json",
            dict(
                train=1,
                validation=1,
                test=1,
                seed=17,
                score="exact",
                rows=[],
                prompt={"Question": ["row", "question"]},
                answer=["row", "answer"],
            ),
        )
        return 0

    def command(checkout, *args):
        env = dict(
            os.environ,
            PYTHONPATH=str(checkout),
            OPENAI_API_KEY="offline-dataset-validation",
            OPENAI_BASE_URL="http://127.0.0.1:1",
            MODEL_NAME="offline-dataset-model",
            XDG_CONFIG_HOME=str(root / "user-config"),
        )
        result = subprocess.run(
            [sys.executable, *args],
            cwd=checkout,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr or result.stdout
        return result.stdout

    def validate(core, staged, job_root, relative, local, attempt):
        assert local
        command(
            staged,
            "-m",
            "corsi",
            "prepare",
            "--config",
            relative,
            "--output",
            str(root / "prepared"),
            "--offline",
            "--format",
            "json",
        )

    monkeypatch.setattr(dataset, "launch_native_chat", supply_mapping)
    monkeypatch.setattr(dataset, "_validate_candidate", validate)
    dataset._run(core, workspace, job, project / ".agents/skills", slug, str(source), source, "", 19000)
    status = dataset.status(core, workspace, job.name)
    assert status["status"] == "review", status.get("error")
    assert dataset.apply(core, workspace, job.name)["status"] == "applied"

    benchmarks = workspace / "corsi/adapters/benchmark"
    assert {p.name for p in (benchmarks / slug).iterdir()} == {
        "__init__.py",
        "benchmark.py",
    }
    assert not (benchmarks / f"{slug}.py").exists()
    assert not (benchmarks / f"{slug}_data.py").exists()
    plan = json.loads(command(workspace, "-m", "corsi", "agent", "plan", "--config", relative, "--format", "json"))
    assert plan["status"] == "planned"
    baseline = workspace / relative
    flat = json.loads(baseline.read_text())
    assert "schema_version" not in flat and flat["target"]["kind"] == "agent"
    assert flat["orchestrator"]["use"] == "evaluation" and flat["loop"]["max_attempts"] == 0
    assert flat["evaluation"]["benchmark"]["module"] == "corsi.adapters.benchmark.fixture_sums.benchmark"
    assert (workspace / "corsi/adapters/benchmark/registry.py").read_bytes() == (
        project / "corsi/adapters/benchmark/registry.py"
    ).read_bytes()
    assert (workspace / "corsi/report/reading.py").read_bytes() == (
        project / "corsi/report/reading.py"
    ).read_bytes()
    assert not {"extends", "dataset", "method", "harness"} & flat.keys()
    assert not baseline.with_name("dataset.yaml").exists()

    command(
        workspace,
        "-c",
        """
from pathlib import Path
import sys
from corsi.adapters.benchmark.binding import resolve_type
from corsi.contracts.benchmark import Task
from corsi.application.experiment import load_experiment
from corsi.substrate.preparation import PreparationContext, ScoringContext

root = Path(sys.argv[1])
config = load_experiment(Path(sys.argv[2]) / "baseline.yaml")["config"]["evaluation"]["benchmark"]
cls = resolve_type(config)
options = config["config"]
prepared = cls.prepare(options, PreparationContext(root, "grading", "fixture", None))
assert prepared["conditions"]["metrics"]["correct"]["label"] == "Accuracy"
assert prepared["public_artifacts"] == [] and len(prepared["private_artifacts"]) == 2
grade = cls.create(prepared, ScoringContext(
    prepared, options, directory=root, run_id="grading", root_id="fixture",
))
assert {row["split"] for row in prepared["tasks"]} == {"train", "val", "test"}
answers = ["2", "4", "6"]
for row in prepared["tasks"]:
    task = Task(**row)
    answer = answers[int(task.task_id)]
    assert "expected" not in task.public_input
    output = dict(status="completed", snapshot_id="fixture", task_id=task.task_id,
                  content_id=task.content_id, repetition=task.repetition, answer=answer,
                  elapsed=0, payload={}, artifacts=[])
    assert grade.grade(task, output, timeout=1)["scores"]["correct"] == 1
    assert grade.grade(task, dict(output, answer="wrong"), timeout=1)["scores"]["correct"] == 0
""",
        str(root / "prepared"),
        str(Path(relative).parent),
    )
