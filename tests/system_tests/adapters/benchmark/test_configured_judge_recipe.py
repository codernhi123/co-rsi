"""Real managed prepare/execute/grade/Gate/commit and resume, without model APIs."""

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe


@pytest.mark.parametrize("interrupt_before_gate", [False, True])
@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.replay_e2e
def test_configured_judge_complete_recipe_and_resume(recipe_config, tmp_path, interrupt_before_gate):
    rows = []
    for split in ("train", "val", "test"):
        checks = []
        for name, required in [("required", True), ("explanation", False)]:
            checks.append(
                dict(
                    id=name,
                    source="Include required explanation",
                    method="contains",
                    evidence=["answer"],
                    required=required,
                    weight=1,
                    params={"text": name},
                    feedback=True,
                )
            )
        rows.append(
            dict(
                plan=dict(task_id="analysis-" + split, requirements="Include required explanation", checks=checks),
                split=split,
                evidence=[dict(id="answer", source="answer", name="answer", format="text", selector={}, public=True)],
                references={},
            )
        )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(rows))
    value = recipe_config
    value["target"]["adapter"] = dict(module="tests.support.configured_judge", name="TextTarget")
    value["evaluation"]["benchmark"] = dict(
        module="corsi.adapters.benchmark.configured.benchmark",
        name="ConfiguredBenchmark",
        config={"manifest": str(manifest)},
    )
    value["evaluation"]["primary_metric"] = "quality_lower_bound"
    value["orchestrator"]["operators"]["gate"] = dict(
        use="task_function_gate", config=dict(function=dict(module="examples.configured_judge.src.gate", name="admit"))
    )
    recipe = normalize_recipe(value, base_dir=tmp_path)
    directory = tmp_path / "run"
    before_interruption = {}
    with create_run(recipe, run_dir=directory) as run:
        if interrupt_before_gate:
            evaluate = run._kernel.evaluate

            def interrupt(evaluation_id, *args, **kwargs):
                report = evaluate(evaluation_id, *args, **kwargs)
                if evaluation_id == "attempt-0:candidate-val":
                    raise InterruptedError("after committed candidate evaluation")
                return report

            run._kernel.evaluate = interrupt
            with pytest.raises(InterruptedError):
                run.run()
            before_interruption = {p: p.read_bytes() for p in (directory / "grading-evidence").rglob("judge/*.json")}
            assert before_interruption
        else:
            result = run.run()
            root, child = run.candidates()
    if interrupt_before_gate:
        with resume_run(directory) as run:
            result = run.run()
            root, child = run.candidates()
        assert all(p.read_bytes() == data for p, data in before_interruption.items())
        new_reports = set((directory / "grading-evidence").rglob("judge/*.json")) - set(before_interruption)
        assert all(json.loads(p.read_text())["task_id"] == "analysis-test" for p in new_reports)
    assert child["status"] == "promoted", child
    assert result["selected_version"] == child["snapshot_id"]
    reports = list((directory / "grading-evidence").rglob("judge/*.json"))
    assert reports
    decoded = [json.loads(p.read_text()) for p in reports]
    assert all(r["schema"] == "judge.report.v1" for r in decoded)
    assert {r["metrics"]["quality_lower_bound"] for r in decoded} == {0.5, 1.0}
    assert all(r["usage"]["requests"] == 0 for r in decoded)
    before = {p: str(p.stat().st_mtime_ns) for p in reports}
    with resume_run(directory) as run:
        assert run.run() == result
    assert {p: str(p.stat().st_mtime_ns) for p in reports} == before
