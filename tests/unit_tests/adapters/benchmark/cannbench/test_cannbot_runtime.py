"""Shared-suite reuse with complete, source-bound scores."""

from types import SimpleNamespace

import pytest

from corsi.adapters.benchmark.cannbench.benchmark import CannBench
from corsi.adapters.shared.project_bundle import digest, pack
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs


@pytest.mark.parametrize("automatic", [False, True])
def test_train_reuses_verified_validation_for_same_source(tmp_path, monkeypatch, automatic):
    dataset, source, _ = inputs(tmp_path)
    config = CannBench.resolve_config(
        dict(
            variant="fixed-operator",
            dataset_root=str(dataset),
            operator="level1/exp",
            mode="official",
            eval=dict(command="bash scripts/run_evaluation.sh", timeout=60),
            profiling=dict(enabled=True, automatic=automatic),
        ),
        base_dir=None,
    )
    directory = tmp_path / "grading"
    directory.mkdir()
    benchmark = CannBench(directory, "run", config, "revision", "grader", "runtime")._executor()
    data = pack(source)
    path = directory / "source.tar.gz"
    path.write_bytes(data)
    project = dict(path="source.tar.gz", sha256=digest(data))
    count = []

    def measure(task, data, project, **kwargs):
        count.append(task.split)
        return dict(
            scores=dict(correct=1.0, score=37.5),
            artifacts=[project],
            public_feedback=dict(
                counts=dict(total_cases=1, passed_cases=1, failed_cases=0),
                cases=[dict(case_id="case_1", status="success", elapsed_us=5)],
                profiler=dict(available=False, reason="Only case timings are projected"),
            ),
        )

    monkeypatch.setattr(benchmark, "_official", measure)
    profiles = []
    monkeypatch.setattr(benchmark, "measure_probe", lambda *a, **kw: profiles.append(kw) or dict(available=False))
    task = SimpleNamespace(split="val", public_input=dict(spec_dir="level1/exp"))
    validation = benchmark.grade_official_project(task, data, project, timeout=60)
    task.split = "train"
    train = benchmark.grade_official_project(task, data, project, timeout=60)
    assert train["public_feedback"]["collection"]["schema"] == "corsi-cannbot-collection-v1"
    assert count == ["val"]
    assert train["scores"] == validation["scores"] == dict(correct=1.0, score=37.5)
    assert train["public_feedback"]["reuse"]["policy"] == "same-run-shared-public-suite"
    if automatic:
        assert len(profiles) == 1
        benchmark.grade_official_project(task, data, project, timeout=60)
        assert count == ["val"] and len(profiles) == 1
    (source / "cann_bench/__init__.py").write_bytes(b"new source")
    data = pack(source)
    path.write_bytes(data)
    project = dict(path="source.tar.gz", sha256=digest(data))
    benchmark.grade_official_project(task, data, project, timeout=60)
    assert count == ["val", "train"]


def test_aggregate_score_with_oom_missing_primary_timing_is_not_fully_measured():
    from corsi.adapters.benchmark.cannbench.measurements.feedback_cache import complete

    # R10 official baseline: correctness passed but one performance phase OOMed.
    result = dict(
        scores=dict(correct=1.0, score=43.97800933165138),
        public_feedback=dict(
            counts=dict(total_cases=2, passed_cases=2, failed_cases=0),
            cases=[
                dict(status="success", elapsed_us=228.87, perf_collection_failed=False),
                dict(status="success", perf_collection_failed=True),
            ],
        ),
    )
    assert not complete(result)
