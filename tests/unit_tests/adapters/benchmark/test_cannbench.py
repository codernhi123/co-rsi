# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""CANNBench dataset scanning, split determinism and report grading."""

import io
import json
import os
import tarfile
from pathlib import Path

import pytest

from corsi.adapters.benchmark.cannbench import benchmark as cannbench
from corsi.adapters.benchmark.cannbench.benchmark import (
    CannBench,
    dataset_revision,
    locate_tasks,
    partition,
    scan_operators,
)
from corsi.adapters.shared import project_bundle as _bundle
from corsi.contracts.benchmark import AdapterError, Task, aggregate_scores, validate_metrics
from corsi.kernel.evaluation.evaluator import _execution_result
from corsi.substrate.configuration import ConfigurationError
from corsi.substrate.preparation import ScoringContext

SPECS = {
    "desc.md": "# 算子说明\n",
    "cases.yaml": "cases: []\n",
    "cases.csv": "shape\n",
    "golden.py": "def golden():\n    return 1\n",
}


def write_operator(root, level, name, official=None, category="math"):
    directory = root / "cann-bench" / "tasks" / f"level{level}" / name
    directory.mkdir(parents=True)
    proto = f"operator:\n  name: {official or name.capitalize()}\n  category: {category}\n  difficulty: L{level}\n"
    (directory / "proto.yaml").write_text(proto, encoding="utf-8")
    for file, content in SPECS.items():
        (directory / file).write_text(content, encoding="utf-8")
    return directory


@pytest.fixture
def dataset(tmp_path):
    root = tmp_path / "data"
    write_operator(root, 1, "exp")
    write_operator(root, 1, "swi_glu", official="SwiGlu", category="activation")
    write_operator(root, 2, "gcd")
    return root


def test_scan_reads_official_names_and_revision_tracks_specs(dataset):
    direct = locate_tasks(dataset)
    assert direct == dataset / "cann-bench" / "tasks"
    assert locate_tasks(dataset / "cann-bench") == direct
    with pytest.raises(ConfigurationError):
        locate_tasks(Path(dataset) / "cann-bench" / "tasks" / "level1" / "exp")
    (dataset / "cann-bench" / "tasks" / "level1" / "empty").mkdir()
    records = scan_operators(dataset)
    assert [record["task_id"] for record in records] == ["level1/exp", "level1/swi_glu", "level2/gcd"]
    assert [record["official_name"] for record in records] == ["Exp", "SwiGlu", "Gcd"]
    assert records[1]["category"] == "activation" and records[2]["level"] == 2
    assert len(scan_operators(dataset, [2])) == 1
    first = dataset_revision(records)
    assert first == dataset_revision(scan_operators(dataset))
    (dataset / "cann-bench" / "tasks" / "level1" / "exp" / "cases.csv").write_text("shape\n1,2\n", encoding="utf-8")
    assert dataset_revision(scan_operators(dataset)) != first


def test_partition_is_seeded_disjoint_and_keeps_gate(dataset):
    records = scan_operators(dataset)
    train, val, test = partition(records, train=1, val=1, test=1, seed=7)
    picked = [record["task_id"] for record in train + val + test]
    assert len(picked) == len(set(picked)) == 3
    again = partition(records, train=1, val=1, test=1, seed=7)
    assert [record["task_id"] for record in again[1]] == [record["task_id"] for record in val]
    with pytest.raises(ConfigurationError):
        partition(records, train=1, val=0, test=0, seed=0)
    with pytest.raises(ConfigurationError):
        partition(records, train=2, val=2, test=2, seed=0)


def test_config_validation_rejects_unknown_and_incomplete_values(dataset):
    with pytest.raises(ConfigurationError):
        CannBench.resolve_config({"variant": "operator-split", "dataset_root": str(dataset), "extra": 1}, base_dir=None)
    with pytest.raises(ConfigurationError):
        CannBench.resolve_config({"variant": "operator-split"}, base_dir=None)
    with pytest.raises(ConfigurationError):
        CannBench.resolve_config({"variant": "operator-split", "dataset_root": "relative", "val": 1}, base_dir=None)
    with pytest.raises(ConfigurationError):
        CannBench.resolve_config(
            {"variant": "operator-split", "dataset_root": str(dataset), "val": 0},
            base_dir=None,
        )
    with pytest.raises(ConfigurationError, match="requires an eval mapping"):
        CannBench.resolve_config(
            {"variant": "operator-split", "dataset_root": str(dataset), "val": 1},
            base_dir=None,
        )
    config = CannBench.resolve_config(
        {
            "variant": "operator-split",
            "dataset_root": str(dataset),
            "val": 1,
            "eval": {"command": "evaluate {project}"},
        },
        base_dir=None,
    )
    assert config["mode"] == "official"
    assert config["eval"]["kind"] == "local"
    assert config["report_glob"] == "**/cann_final_eval_*.json"
    with pytest.raises(ConfigurationError, match="mode"):
        CannBench.resolve_config(
            {
                "variant": "operator-split",
                "dataset_root": str(dataset),
                "val": 1,
                "mode": "stub",
                "eval": {"command": "evaluate {project}"},
            },
            base_dir=None,
        )


def test_named_cannbench_requires_explicit_supported_variant(dataset):
    with pytest.raises(ConfigurationError, match="train"):
        CannBench.resolve_config(
            dict(variant="fixed-operator", dataset_root=str(dataset), operator="level1/exp", train=True),
            base_dir=None,
        )


@pytest.mark.parametrize(
    "reference",
    [
        {"use": "cannbench"},
        {"use": "cannbench", "variant": "unknown"},
        {"use": "cannbench-operators"},
        {"use": "cannbench-product"},
        {"use": "cannbench", "variant": "fixed-operator", "config": {"variant": "operator-split"}},
    ],
)
def test_named_cannbench_rejects_ambiguous_or_unknown_variant(reference):
    from corsi.adapters.benchmark.binding import resolve_reference

    with pytest.raises(ValueError):
        resolve_reference(reference)


def test_prepare_declares_conditions_and_split_tasks(dataset):
    config = CannBench.resolve_config(
        {
            "variant": "operator-split",
            "dataset_root": str(dataset),
            "levels": [1],
            "train": 1,
            "val": 1,
            "test": 0,
            "seed": 3,
            "eval": {"command": "evaluate {project}", "timeout": 45},
        },
        base_dir=None,
    )
    prepared = CannBench.prepare(config, None)
    assert prepared["schema_version"] == 2
    assert prepared["public_artifacts"] == [] and prepared["private_artifacts"] == []
    splits = [task["split"] for task in prepared["tasks"]]
    assert splits == ["train", "val"]
    conditions = prepared["conditions"]
    assert set(conditions) == {
        "grader_id",
        "runtime_id",
        "metrics",
        "primary_metric",
        "execution",
        "grading",
    }
    assert conditions["grader_id"].startswith("cannbench:")
    assert conditions["grader_id"].endswith(":official:v1")
    assert conditions["grading"] == {
        "mode": "official",
        "kind": "local",
        "command": "evaluate {project}",
        "cwd": "",
        "device": "",
        "ssh_host": "",
        "ssh_user": "",
        "remote_workdir": "",
        "timeout": 45,
        "variant": "operator-split",
        "suite_policy": "disjoint-operators",
        "report_glob": "**/cann_final_eval_*.json",
        "fallback_glob": "**/*_eval_*.json",
    }
    assert set(conditions["execution"]) == {
        "measurement_config",
        "adapter",
        "dataset_revision",
        "dataset_full_revision",
        "variant",
    }
    assert conditions["primary_metric"] == "score"
    assert set(conditions["metrics"]) == {"correct", "score"}
    validate_metrics(conditions["metrics"])
    assert all(metric["failure_score"] == 0 for metric in conditions["metrics"].values())
    fields = {"task_id", "official_name", "category", "difficulty", "spec_dir"}
    assert all(set(task["public_input"]) == fields for task in prepared["tasks"])


def test_create_rejects_changed_dataset_or_mode(dataset):
    config = CannBench.resolve_config(
        {"variant": "operator-split", "dataset_root": str(dataset), "val": 1,
         "eval": {"command": "evaluate {project}"}},
        base_dir=None,
    )
    prepared = CannBench.prepare(config, None)
    context = ScoringContext(prepared, config, directory=dataset, run_id="run-1", root_id="root")
    instance = CannBench.create(prepared, context)
    assert instance.grader_id == prepared["conditions"]["grader_id"]
    assert instance.runtime_id == prepared["conditions"]["runtime_id"]
    stale = dict(
        prepared,
        conditions=dict(prepared["conditions"], execution={"adapter": "x", "dataset_revision": "0"}),
    )
    with pytest.raises(ValueError):
        CannBench.create(stale, context)
    regraded = dict(prepared, conditions=dict(prepared["conditions"], grading={"mode": "stub"}))
    with pytest.raises(ValueError, match="grading mode changed"):
        CannBench.create(regraded, context)
    wrong_grader = dict(prepared, conditions=dict(prepared["conditions"], grader_id="incorrect"))
    with pytest.raises(ValueError, match="grader_id"):
        CannBench.create(wrong_grader, context)


def behavioral_scores(report):
    return cannbench._scores(report)


def test_report_scores_and_aggregate_use_declared_metrics():
    assert behavioral_scores({"overall_score": 92.5, "total_cases": 4, "passed_cases": 4, "failed_cases": 0}) == {
        "correct": 1.0,
        "score": 92.5,
    }
    single = {
        "overall_score": 140.0,
        "operators": [{"total_cases": 2, "passed_cases": 2, "failed_cases": 0}],
    }
    assert behavioral_scores(single) == {"correct": 1.0, "score": 140.0}
    assert behavioral_scores({"total_cases": 0, "passed_cases": 0, "failed_cases": 0}) is None
    assert behavioral_scores({"overall_score": "high"}) is None
    assert aggregate_scores(CannBench.metrics, []) == {}
    assert aggregate_scores(CannBench.metrics, [{"correct": 1.0, "score": 90.0}, {"correct": 0.0, "score": 10.0}]) == {
        "correct": 0.5,
        "score": 50.0,
    }


def build_candidate(run_dir, name="main.cpp"):
    project = run_dir / "candidate"
    project.mkdir()
    (project / name).write_text("// kernel\n", encoding="utf-8")
    data = _bundle.pack(project)
    reference = run_dir / "target-outputs" / "candidate.tar.gz"
    reference.parent.mkdir(exist_ok=True)
    reference.write_bytes(data)
    return dict(path="target-outputs/candidate.tar.gz", sha256=_bundle.digest(data))


def prepared_pair(dataset, tmp_path, eval_config=None):
    config = CannBench.resolve_config(
        {
            "variant": "operator-split",
            "dataset_root": str(dataset),
            "levels": [1],
            "val": 1,
            "eval": eval_config if eval_config is not None else {
                "command": "evaluate {project} {reports}",
            },
        },
        base_dir=None,
    )
    prepared = CannBench.prepare(config, None)
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    context = ScoringContext(prepared, config, directory=run_dir, run_id="run-1", root_id="root")
    task = Task(**next(item for item in prepared["tasks"] if item["split"] == "val"))
    return CannBench.create(prepared, context), run_dir, task


def execution_result(task, artifact, *, status="completed", task_id=None):
    receipt = dict(
        status=status,
        elapsed=0.0,
        artifacts=[artifact],
        output=dict(
            task_id=task_id or task.task_id, content_id=task.content_id, repetition=task.repetition, project=artifact
        ),
    )
    return _execution_result(receipt, task, "snapshot", None)


def score_and_accept(benchmark, task, result, *, timeout):
    """Exercise execution-side measurement followed by policy-only acceptance."""
    if result["status"] != "failed" and "score_receipt" not in result:
        project, data = benchmark._project(result["payload"], result["artifacts"])
        receipt = benchmark._executor().score_project(result["snapshot_id"], task, data, project, timeout=timeout)
        result = dict(result, score_receipt=receipt, artifacts=receipt["artifacts"])
    return benchmark.grade(task, result, timeout=timeout)


def test_official_grading_rejects_changed_project_before_dispatch(dataset, tmp_path, monkeypatch):
    benchmark, run_dir, task = prepared_pair(dataset, tmp_path)
    reference = build_candidate(run_dir)
    output = execution_result(task, reference)

    def reject_dispatch(*args, **kwargs):
        pytest.fail("A changed project must never reach the verification command")

    monkeypatch.setattr(cannbench.client, "measure", reject_dispatch)
    (run_dir / reference["path"]).write_bytes(b"tampered")
    with pytest.raises(AdapterError, match="project bundle changed") as info:
        benchmark.grade(task, output, timeout=30)
    assert info.value.fatal and not info.value.retryable


def test_failed_or_mismatched_outputs_score_the_failure_floor(dataset, tmp_path):
    benchmark, run_dir, task = prepared_pair(dataset, tmp_path)
    reference = build_candidate(run_dir)
    failed = benchmark.grade(task, execution_result(task, reference, status="failed"), timeout=30)
    assert failed["scores"] == {"correct": 0.0, "score": 0.0}
    assert failed["artifacts"] == [reference]
    with pytest.raises(AdapterError) as error:
        execution_result(task, reference, task_id="level1/other")
    assert error.value.fatal


def test_official_grading_runs_template_and_reads_newest_report(dataset, tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_EXECUTION_ID", "cannbench-official")
    command = "bash eval.sh {project} {task_dir} {operator} {device} {reports}"
    benchmark, run_dir, task = prepared_pair(
        dataset,
        tmp_path,
        eval_config=dict(command=command, cwd="/opt/cann-bench", device="7", timeout=60),
    )
    seen = []

    def fake_run(argv, *, cwd=None, timeout=None, env=None):
        seen.append(dict(argv=[str(part) for part in argv], cwd=cwd, timeout=timeout))
        workspace = sorted((run_dir / "grading-workspaces").iterdir())[-1]
        reports = workspace / "reports"
        stale = reports / "cann_final_eval_old.json"
        stale.write_text(json.dumps({"overall_score": 1.0}), encoding="utf-8")
        os.utime(stale, (1, 1))
        (reports / "cann_final_eval_new.json").write_text(
            json.dumps(
                {
                    "overall_score": 88.0,
                    "total_cases": 5,
                    "passed_cases": 5,
                    "failed_cases": 0,
                    "result_stage": "final",
                    "contains_performance": True,
                    "operators": [{"rel_path": task.task_id, "operator": task.public_input["official_name"]}],
                }
            ),
            encoding="utf-8",
        )
        return dict(code=0, stdout="", stderr="", timed_out=False)

    monkeypatch.setattr(cannbench.client, "run", fake_run)
    reference = build_candidate(run_dir)
    output = execution_result(task, reference)
    grade = benchmark.grade(task, output, timeout=120)
    assert grade["scores"] == {"correct": 1.0, "score": 88.0}
    assert len(grade["artifacts"]) == 3
    report_ref = grade["artifacts"][1]
    report = json.loads((run_dir / report_ref["path"]).read_bytes())
    assert report["overall_score"] == 88.0
    script = " ".join(seen[0]["argv"])
    assert "tasks/level1/exp" in script and "Exp" in script and " 7 " in script
    assert seen[0]["timeout"] <= 120
    assert len(seen) == 1


def test_official_grading_without_report_is_retryable(dataset, tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_EXECUTION_ID", "cannbench-no-report")
    benchmark, run_dir, task = prepared_pair(
        dataset,
        tmp_path,
        eval_config=dict(command="bash eval.sh {project} {reports}", timeout=30),
    )
    monkeypatch.setattr(
        cannbench.client,
        "run",
        lambda argv, *, cwd=None, timeout=None, env=None: dict(code=1, stdout="", stderr="boom", timed_out=False),
    )
    reference = build_candidate(run_dir)
    output = execution_result(task, reference)
    with pytest.raises(AdapterError) as error:
        benchmark.grade(task, output, timeout=60)
    assert error.value.retryable and not error.value.fatal


def test_unpack_accepts_an_archive_root_entry(tmp_path):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w:gz") as archive:
        root = tarfile.TarInfo("./")
        root.type = tarfile.DIRTYPE
        archive.addfile(root)
        body = b"score\n"
        report = tarfile.TarInfo("./reports/a.json")
        report.size = len(body)
        archive.addfile(report, io.BytesIO(body))
    destination = _bundle.unpack(payload.getvalue(), tmp_path / "out")
    assert (destination / "reports" / "a.json").read_bytes() == b"score\n"


@pytest.mark.parametrize(
    "update",
    [
        {"result_stage": "correctness"},
    ],
)
def test_rejects_incomplete_or_inconsistent_official_scores(update):
    report = dict(
        overall_score=57.8,
        total_cases=4,
        passed_cases=4,
        failed_cases=0,
        result_stage="final",
        contains_performance=True,
    )
    assert cannbench._scores(dict(report, **update)) is None


@pytest.mark.parametrize("variant", ["valid"])
def test_ssh_transfer_preserves_binary_project_and_reports(dataset, tmp_path, monkeypatch, variant):
    monkeypatch.setenv("CORSI_EXECUTION_ID", "cannbench-ssh-substitute")
    from corsi.adapters.shared.project_bundle import pack, unpack

    benchmark, run_dir, task = prepared_pair(
        dataset,
        tmp_path,
        eval_config=dict(kind="ssh", ssh_host="example", command="evaluate {project} {reports}", timeout=60),
    )
    reference = build_candidate(run_dir)
    remote = tmp_path / "remote"
    remote.mkdir()
    (remote / "cann_final_eval_test.json").write_text(
        json.dumps(
            dict(
                overall_score="invalid" if variant == "invalid_score" else 58.1,
                total_cases=20,
                passed_cases=20,
                failed_cases=0,
                result_stage="correctness" if variant == "correctness_only" else "final",
                contains_performance=True,
                operators=[
                    dict(
                        rel_path="level1/other" if variant == "wrong_operator" else task.task_id,
                        operator=task.public_input["official_name"],
                    )
                ],
            )
        )
    )

    def _logs_tar(text: bytes) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            info = tarfile.TarInfo("stdout.log")
            info.size = len(text)
            tf.addfile(info, io.BytesIO(text))
        return buf.getvalue()

    def transfer(config, script, *, timeout, data=None):
        if data is not None:
            assert (unpack(data, tmp_path / "uploaded") / "main.cpp").read_bytes() == (
                run_dir / "candidate/main.cpp"
            ).read_bytes()
            body = b""
        elif "tar --exclude=prof_data" in script:
            body = pack(remote)
        elif "runner.py" in script:
            body = json.dumps({"pgid": 4242, "runner_pid": 4242}).encode("utf-8")
        elif "status.json" in script:
            body = json.dumps({"alive": False, "status": "completed", "returncode": 0}).encode("utf-8")
        elif "'clean'" in script:
            body = json.dumps({"clean": True}).encode("utf-8")
        elif "stdout.log" in script:
            body = _logs_tar(b"measured")
        else:
            body = pack(remote)
        return dict(code=0, stdout=body, stderr=b"", timed_out=False)

    monkeypatch.setattr(cannbench.client, "_ssh_binary", transfer)
    output = execution_result(task, reference)
    if variant != "valid":
        message, fatal = {
            "wrong_operator": ("belongs to a different operator", True),
            "correctness_only": ("requires a final performance report", False),
            "invalid_score": ("has no usable score", False),
        }[variant]
        with pytest.raises(AdapterError, match=message) as info:
            benchmark.grade(task, output, timeout=60)
        assert info.value.fatal is fatal
        assert info.value.retryable is not fatal
        return
    result = score_and_accept(benchmark, task, output, timeout=60)
    assert result["scores"] == dict(correct=1.0, score=58.1)
    assert len(result["artifacts"]) == 3


@pytest.mark.parametrize("code,timed_out", [(-1, True)])
def test_remote_dispatch_with_unknown_completion_is_not_retryable(dataset, tmp_path, monkeypatch, code, timed_out):
    monkeypatch.setenv("CORSI_EXECUTION_ID", "cannbench-remote-uncertain")
    benchmark, run_dir, task = prepared_pair(
        dataset,
        tmp_path,
        eval_config=dict(kind="ssh", ssh_host="example", command="evaluate {project} {reports}", timeout=60),
    )
    reference = build_candidate(run_dir)

    def stage(config, script, *, timeout, data=None):
        if data is not None:
            return dict(code=0, stdout=b"", stderr=b"", timed_out=False)
        assert "tar --exclude=prof_data" not in script, "Do not download reports as though the dispatch completed"
        return dict(code=code, stdout=b"", stderr=b"", timed_out=timed_out)

    monkeypatch.setattr(cannbench.client, "_ssh_binary", stage)
    with pytest.raises(AdapterError, match="completion is unconfirmed") as info:
        benchmark.grade(task, execution_result(task, reference), timeout=60)
    assert info.value.fatal and not info.value.retryable
    status = info.value.facts["remote_execution"]
    evidence = json.loads((run_dir / status["evidence"]["path"]).read_bytes())
    assert status["status"] == evidence["status"] == "uncertain"
    dispatch = json.loads((run_dir / evidence["dispatch"]["path"]).read_bytes())
    assert dispatch["attempt_id"] in dispatch["remote_reports"]
    assert (run_dir / evidence["execution_log"]["path"]).is_file()


def test_official_ssh_evaluation_preserves_delivery_config(dataset):
    argv = cannbench.client._ssh_argv({"ssh_host": "192.0.2.1", "ssh_user": "root"}, "mkdir -p /tmp/x && tar -xzf -")
    assert argv[-1] == "bash -lc 'mkdir -p /tmp/x && tar -xzf -'"
    assert argv[-2] == "root@192.0.2.1"
    config = CannBench.resolve_config(
        {
            "variant": "operator-split",
            "dataset_root": str(dataset),
            "val": 1,
            "eval": {
                "kind": "ssh",
                "ssh_host": "example",
                "ssh_user": "root",
                "cwd": "/srv/cannbench/cann-bench",
                "command": "evaluate {project}",
                "password_env": "TEST_SSH_PASSWORD",
                "remote_workdir": "/tmp/{nonce}",
            },
        },
        base_dir=None,
    )["eval"]
    assert config["password_env"] == "TEST_SSH_PASSWORD"
    assert config["remote_workdir"] == "/tmp/{nonce}"
    assert "upload" not in config and "remote_project" not in config
