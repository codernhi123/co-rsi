# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import copy
import json
from pathlib import Path

import pytest

from corsi.adapters.benchmark.cannbench.benchmark import CannBench
from corsi.adapters.target.cannbench import client
from corsi.adapters.target.cannbench.product import CannBenchProduct
from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.evaluation.evaluator import _execution_result
from corsi.substrate.preparation import ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from examples.cannbench.src.optimize_operator import prepare_seed
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs


@pytest.fixture
def scored_execution(tmp_path, monkeypatch):
    dataset, source, _ = inputs(tmp_path)
    seed = prepare_seed(source, tmp_path / "seed", dataset_root=dataset, operator="level1/exp")
    config = CannBench.resolve_config(dict(
        variant="fixed-operator", dataset_root=str(dataset), operator="level1/exp", mode="official",
        eval=dict(command="measure", timeout=60),
    ), base_dir=None)
    prepared = CannBench.prepare(config, None)
    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "test"))
    snapshot = store.capture(seed, [p.relative_to(seed).as_posix() for p in seed.rglob("*") if p.is_file()])
    task = Task(**next(t for t in prepared["tasks"] if t["split"] == "val"))
    measured = []

    def measure(executor, received_task, data, **kwargs):
        measured.append(received_task.task_id)
        report = dict(
            overall_score=73.0, total_cases=1, passed_cases=1, failed_cases=0,
            result_stage="final", contains_performance=True,
            operators=[dict(operator="Exp", rel_path="level1/exp", cases=[])],
        )
        execution = dict(code=0, timed_out=False, stdout="", stderr="", device_assignment={})
        refs = [executor.write_evidence(name, json.dumps(value).encode())
                for name, value in [("report.json", report), ("execution.json", execution)]]
        return report, refs[0], refs[1], execution, {"device": "0"}

    monkeypatch.setattr(client, "measure", measure)
    runtime = dict(directory=store.directory.parent, run_id="run", conditions=prepared["conditions"]["execution"],
                   evaluation_conditions={k: prepared["conditions"][k] for k in ("runtime_id", "grader_id", "metrics")})
    target = CannBenchProduct.from_runtime({"operator": "level1/exp"}, runtime)
    raw = target.execute(snapshot.snapshot_id, task, timeout=60)
    result = _execution_result(raw, task, snapshot.snapshot_id, target)
    benchmark = CannBench.create(prepared, ScoringContext(
        prepared, config, directory=store.directory.parent, run_id="run", root_id=snapshot.snapshot_id,
    ))
    return benchmark, task, result, measured


def test_target_measures_and_benchmark_only_accepts(scored_execution):
    benchmark, task, result, measured = scored_execution
    assert len(measured) == 1
    assert not CannBenchProduct.retry_safe and not benchmark.retry_safe
    assert result["score_receipt"]["scores"] == {"correct": 1.0, "score": 73.0}
    grade = benchmark.grade(task, result, timeout=1)
    assert grade["scores"] == {"correct": 1.0, "score": 73.0}
    assert benchmark.grade(task, result, timeout=1) == grade
    assert len(measured) == 1


def test_target_rejects_changed_conditions_before_measuring(scored_execution):
    benchmark, _, _, measured = scored_execution
    prepared = CannBench.prepare(benchmark.config, None)
    runtime = dict(
        directory=benchmark.directory, run_id="run", conditions=prepared["conditions"]["execution"],
        evaluation_conditions={k: prepared["conditions"][k] for k in ("runtime_id", "grader_id", "metrics")},
    )
    (Path(benchmark.config["dataset_root"]) / "tasks/level1/exp/cases.yaml").write_text("cases: [{case_id: 99}]")
    with pytest.raises(ValueError, match="conditions changed"):
        CannBenchProduct.from_runtime({"operator": "level1/exp"}, runtime)
    assert len(measured) == 1


@pytest.mark.parametrize("fault", ["conditions", "bytes"])
def test_benchmark_rejects_unassociated_or_changed_scores(scored_execution, fault):
    benchmark, task, original, measured = scored_execution
    result = copy.deepcopy(original)
    receipt = result["score_receipt"]
    if fault == "null":
        result["score_receipt"] = None
    elif fault in ("version", "task", "conditions"):
        receipt[{"version": "snapshot_id", "task": "task_id", "conditions": "conditions_id"}[fault]] = "other"
    elif fault == "scores":
        receipt["scores"]["score"] = 100.0
    elif fault == "proof":
        receipt["evidence"]["report"] = {"path": "unpublished", "sha256": "0" * 64}
    else:
        (benchmark.directory / receipt["evidence"]["report"]["path"]).write_text("{}")
    with pytest.raises(AdapterError):
        benchmark.grade(task, result, timeout=1)
    assert len(measured) == 1


def test_missing_receipt_measures_once_and_failed_fallback_does_not_repeat(scored_execution, monkeypatch):
    benchmark, task, original, measured = scored_execution
    result = copy.deepcopy(original)
    result.pop("score_receipt")
    monkeypatch.setenv("CORSI_EXECUTION_ID", "fallback-score-validation")
    monkeypatch.setattr(CannBenchProduct, "execute", lambda *a, **kw: pytest.fail("recursive Target execution"))
    grade = benchmark.grade(task, result, timeout=60)
    assert grade["scores"] == {"correct": 1.0, "score": 73.0}
    assert len(measured) == 2  # One original execution plus exactly one fallback.

    def fail(*args, **kwargs):
        measured.append("fallback")
        raise AdapterError("measurement failed", retryable=True)

    monkeypatch.setattr(client, "measure", fail)
    with pytest.raises(AdapterError, match="measurement failed"):
        benchmark.grade(task, result, timeout=60)
    assert measured.count("fallback") == 1
    assert not benchmark.retry_safe
