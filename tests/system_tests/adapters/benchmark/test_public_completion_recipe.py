import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe


def rows(count=1):
    return [
        dict(
            plan=dict(
                task_id=f"{split}-{i}",
                requirements="Include required explanation",
                checks=[
                    dict(
                        id=k,
                        source="Include required explanation",
                        method="contains",
                        evidence=["answer"],
                        required=k == "required",
                        weight=1,
                        params={"text": k},
                        feedback=True,
                    )
                    for k in ("required", "explanation")
                ],
            ),
            split=split,
            evidence=[dict(id="answer", source="answer", name="answer", format="text", selector={}, public=True)],
            references={},
        )
        for split in ("train", "val", "test")
        for i in range(count if split == "val" else 1)
    ]


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.replay_e2e
def test_hybrid_model_receipt_managed_resume(recipe_config, tmp_path):
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps(rows()))
    v = recipe_config
    v["target"]["adapter"] = dict(module="tests.support.configured_judge", name="TextTarget")
    v["evaluation"]["benchmark"] = dict(
        module="corsi.adapters.benchmark.hybrid.benchmark",
        name="HybridBenchmark",
        config=dict(
            native=dict(module="tests.support.completion_native", name="MeteredNative", config={"manifest": str(path)}),
            checks={"manifest": str(path)},
            native_requirements={"required_pass": 1},
        ),
    )
    v["evaluation"]["primary_metric"] = "native.quality_lower_bound"
    v["loop"]["max_attempts"] = 0
    directory = tmp_path / "run"
    with create_run(normalize_recipe(v, base_dir=tmp_path), run_dir=directory) as run:
        report = run.evaluate(run.root_id, "val", evaluation_id="hybrid-val")
    assert report["complete"] and report["metrics"]["native_pass"] == 1
    log = (directory / "native-grade.log").read_bytes()
    before = {p: p.read_bytes() for p in directory.rglob("*.json") if "grading-evidence" in str(p)}
    with resume_run(directory) as run:
        assert run.evaluate(run.root_id, "val", evaluation_id="hybrid-val") == report
    assert (directory / "native-grade.log").read_bytes() == log
    assert all(p.read_bytes() == data for p, data in before.items())
    # Read actual persisted ledger facts, not the adapter's own asserted totals.
    records = []
    for p in directory.rglob("*.json"):
        try:
            d = json.loads(p.read_text())
        except (ValueError, UnicodeError):
            continue
        if isinstance(d, dict) and d.get("context", {}).get("purpose") == "grading_usage" and "call_id" in d:
            records.append(d)
    unique = {r["call_id"]: r for r in records}
    native = [r for r in unique.values() if r.get("model") == "native-model"]
    assert len(native) == 1 and native[0]["usage"]["input_tokens"] == 10


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.replay_e2e
def test_statistical_gate_on_formal_repeated_task_reports(recipe_config, tmp_path):
    path = tmp_path / "tasks.json"
    path.write_text(json.dumps(rows(5)))
    v = recipe_config
    v["target"]["adapter"] = dict(module="tests.support.configured_judge", name="TextTarget")
    v["evaluation"]["benchmark"] = dict(
        module="corsi.adapters.benchmark.configured.benchmark", name="ConfiguredBenchmark", config={"manifest": str(path)}
    )
    v["evaluation"]["primary_metric"] = "quality_lower_bound"
    v["evaluation"]["repetitions"] = 2
    v["orchestrator"]["operators"]["gate"] = dict(
        use="task_function_gate",
        config=dict(
            function=dict(module="corsi.adapters.benchmark.judge.policy", name="admit"),
            parameters=dict(
                primary_metric="quality_lower_bound",
                min_improvement=0.1,
                statistics=dict(
                    method="paired_bootstrap", confidence=0.95, min_tasks=5, repetitions=2, resamples=1000, seed=17
                ),
            ),
        ),
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(v, base_dir=tmp_path), run_dir=directory) as run:
        result = run.run()
        candidates = run.candidates()
    assert candidates[-1]["status"] == "promoted"
    assert result["selected_version"] == candidates[-1]["snapshot_id"]
    with resume_run(directory) as run:
        assert run.run()["selected_version"] == result["selected_version"]
