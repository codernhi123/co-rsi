# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CannforgeAgent boundary from seed snapshot to the cannforge command and archive."""

import json
import os

import pytest

from corsi.adapters.benchmark.cannbench.benchmark import CannBench, scan_operators
from corsi.adapters.shared.project_bundle import digest, unpack
from corsi.adapters.target.cannbench import client
from corsi.adapters.target.cannbench.cannforge import CannforgeAgent, _project_directory, _slug
from corsi.contracts.benchmark import Task
from corsi.contracts.models import FileState
from corsi.kernel.evaluation.evaluator import _execution_result
from corsi.substrate.configuration import ConfigurationError
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.cannforge import write_fake_cannforge

BRIEF = b"# brief\nKeep the commands reproducible.\n"


@pytest.fixture
def scene(tmp_path, monkeypatch):
    dataset = tmp_path / "data"
    operator = dataset / "tasks/level1/exp"
    operator.mkdir(parents=True)
    (operator / "proto.yaml").write_text("operator:\n  name: Exp\n", encoding="utf-8")
    description = operator / "desc.md"
    description.write_text("# spec\n", encoding="utf-8")
    records = scan_operators(dataset)
    record = records[0]
    task = Task(
        task_id=record["task_id"],
        content_id=record["content_sha256"],
        split="val",
        public_input={"spec_dir": record["spec_dir"], "official_name": record["official_name"]},
    )

    run_dir = tmp_path / "run"
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "seed"))
    snapshot = store.save(build_snapshot({"brief.md": FileState(BRIEF)}))
    benchmark_config = CannBench.resolve_config(dict(
        variant="operator-split", dataset_root=str(dataset), val=1,
        eval=dict(command="measure", timeout=60),
    ), base_dir=None)
    prepared = CannBench.prepare(benchmark_config, None)
    conditions = prepared["conditions"]

    def measure(executor, measured_task, data, **kwargs):
        assert measured_task == task
        report = dict(
            overall_score=73.0, total_cases=1, passed_cases=1, failed_cases=0,
            result_stage="final", contains_performance=True,
            operators=[dict(rel_path="level1/exp", operator="Exp")],
        )
        execution = dict(code=0, timed_out=False, stdout="", stderr="", device_assignment={})
        report_ref = executor.write_evidence("report.json", json.dumps(report).encode())
        log_ref = executor.write_evidence("execution.json", json.dumps(execution).encode())
        return report, report_ref, log_ref, execution, {"device": "0"}

    monkeypatch.setattr(client, "measure", measure)
    return dict(
        benchmark=CannBench(run_dir, "run-1", benchmark_config,
                            conditions["execution"]["dataset_revision"],
                            conditions["grader_id"], conditions["runtime_id"]),
        config=dict(dataset_root=str(dataset), rsi_root=str(tmp_path / "rsi"), timeout=60),
        runtime=dict(
            directory=str(run_dir), run_id="run-1",
            conditions=conditions["execution"],
            evaluation_conditions={k: conditions[k] for k in ("grader_id", "runtime_id", "metrics")},
        ),
        store=store,
        snapshot_id=snapshot.snapshot_id,
        task=task,
        run_dir=run_dir,
        description=description,
    )


@pytest.mark.parametrize(("config", "reason"), [({"mode": "stub"}, "mode: Expected agent")])
def test_config_rejects_unsupported_options(scene, config, reason):
    with pytest.raises(ConfigurationError, match=reason):
        CannforgeAgent.normalize_config(dict(scene["config"], **config), base_dir=None)


def test_config_requires_dataset_and_keeps_formal_agent_mode(scene, tmp_path):
    with pytest.raises(ConfigurationError, match="dataset_root"):
        CannforgeAgent.normalize_config({}, base_dir=None)
    config = CannforgeAgent.normalize_config(
        {"dataset_root": "data", "rsi_root": "rsi", "mode": "agent"}, base_dir=tmp_path,
    )
    assert config["mode"] == "agent"
    assert config["rsi_root"] == scene["config"]["rsi_root"]


def test_from_runtime_rejects_changed_dataset_revision_and_missing_brief(scene):
    assert CannforgeAgent.from_runtime(scene["config"], scene["runtime"])
    other = scene["store"].save(build_snapshot({"other.md": FileState(b"x")}))
    target = CannforgeAgent.from_runtime(scene["config"], scene["runtime"])
    with pytest.raises(ValueError, match="Seed snapshot is missing brief.md"):
        target.execute(other.snapshot_id, scene["task"], timeout=60)
    assert not (scene["run_dir"] / "target-outputs").exists()
    scene["description"].write_text("# changed after preparation\n", encoding="utf-8")
    with pytest.raises(ValueError, match="dataset revision changed since preparation"):
        CannforgeAgent.from_runtime(scene["config"], scene["runtime"])


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell shim")
def test_agent_invokes_cannforge_with_each_snapshot_brief(scene, tmp_path):
    node = write_fake_cannforge(tmp_path / "rsi")
    target = CannforgeAgent.from_runtime(
        dict(scene["config"], node=str(node), agent_mode="dual", rounds=2, attempts=3),
        scene["runtime"],
    )
    task = scene["task"]
    changed_brief = b"# brief\nNew harness instructions.\n"
    edited = scene["store"].save(build_snapshot({"brief.md": FileState(changed_brief)}))
    bundles = set()
    for snapshot_id, brief in ((scene["snapshot_id"], BRIEF), (edited.snapshot_id, changed_brief)):  # test-lint: allow-loop (executes two snapshots and compares resulting bundle digests)
        receipt = target.execute(snapshot_id, task, timeout=60)
        result = _execution_result(receipt, task, snapshot_id, target)
        assert result["status"] == "completed" and result["elapsed"] >= 0
        assert result["snapshot_id"] == snapshot_id
        output = result["payload"]
        assert (output["task_id"], output["content_id"], output["repetition"]) == (
            task.task_id, task.content_id, task.repetition,
        )
        assert output["experiment_id"] == "exp-1"
        assert output["slots"] == [{"task": task.task_id, "passed": ["M0"]}]
        project = (scene["run_dir"] / output["project"]["path"]).read_bytes()
        assert digest(project) == output["project"]["sha256"]
        bundles.add(output["project"]["sha256"])
        assert result["score_receipt"]["snapshot_id"] == snapshot_id
        grade = scene["benchmark"].grade(task, result, timeout=1)
        assert grade["scores"] == {"correct": 1.0, "score": 73.0}
        extracted = unpack(project, tmp_path / snapshot_id)
        assert (extracted / "README.md").read_bytes() == brief
        assert all((extracted / name).is_file() for name in (
            "build.sh", "setup.py", "cann_bench/__init__.py",
        ))
        evidence = scene["run_dir"] / output["evidence"]["path"]
        assert digest(evidence.read_bytes()) == output["evidence"]["sha256"]
        assert json.loads(evidence.read_bytes()) == {
            key: value for key, value in output.items() if key != "evidence"
        }
        assert output["agent_mode"] == "dual" and output["rounds"] == 2
        assert json.loads(output["note"]) == {
            "agent_mode": "dual", "rounds": 2, "attempts": 3, "image": "rsi-cannbench:clean",
        }

    assert len(bundles) == 2


def test_project_directory_prefers_the_shallowest_slug_match(tmp_path):
    assert _slug("level1/swi_glu") == "level1-swi_glu"
    assert _slug("level2/exp") == "level2-exp"
    artifacts = tmp_path / ".rsi" / "experiments" / "exp-1" / "artifacts"
    (artifacts / "nested" / "level1-exp" / "deeper").mkdir(parents=True)
    (artifacts / "level1-exp").mkdir()
    found = _project_directory(tmp_path, "exp-1", "level1/exp")
    assert found == artifacts / "level1-exp"
    assert _project_directory(tmp_path, None, "level1/exp") is None
    assert _project_directory(tmp_path, "missing", "level1/exp") is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell shim")
def test_cannforge_without_artifacts_reports_failure(scene, tmp_path):
    rsi_root = tmp_path / "rsi"
    rsi_root.mkdir()
    shim = rsi_root / "node"
    shim.write_text("#!/bin/sh\necho EXPERIMENT_ID=exp-2\nexit 0\n", encoding="utf-8")
    shim.chmod(0o755)
    target = CannforgeAgent.from_runtime(
        dict(scene["config"], node=str(shim)), scene["runtime"]
    )
    task, snapshot_id = scene["task"], scene["snapshot_id"]
    receipt = target.execute(snapshot_id, task, timeout=60)
    result = _execution_result(receipt, task, snapshot_id, target)
    assert result["status"] == "failed"
    output = result["payload"]
    assert output["experiment_id"] == "exp-2"
    assert "no operator directory" in output["reason"]
    assert "project" not in output
    assert result["artifacts"] == [output["evidence"]]
    evidence = scene["run_dir"] / output["evidence"]["path"]
    assert json.loads(evidence.read_bytes())["reason"] == output["reason"]
