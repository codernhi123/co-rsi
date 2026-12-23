import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe


@pytest.mark.parametrize("evidence_mode", [False, True])
@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.replay_e2e
def test_formal_configured_pairwise_gate_and_interrupted_resume(recipe_config, tmp_path, evidence_mode):
    rows = []
    for split in ("train", "val", "test"):
        rows.append(
            dict(
                plan=dict(
                    task_id="task-" + split,
                    requirements="Include required explanation",
                    checks=[
                        dict(
                            id=k,
                            source="Include required explanation",
                            method="contains",
                            evidence=["answer"],
                            required=(k == "required"),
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
        )
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(rows))
    v = recipe_config
    v["target"]["adapter"] = dict(module="tests.support.configured_judge", name="TextTarget")
    v["evaluation"]["benchmark"] = dict(
        module="corsi.adapters.benchmark.configured.benchmark",
        name="ConfiguredBenchmark",
        config={"manifest": str(manifest)},
    )
    v["evaluation"]["primary_metric"] = "quality_lower_bound"
    v["evaluation"]["pairwise"] = dict(
        module="tests.support.composed_judge",
        name="OfflineConfiguredPairwise",
        config=dict(
            paths=["solver.py"],
            requirements="The solver must be improved.",
            rubric="The controlled fixture optimized marker denotes improvement.",
        ),
    )
    if evidence_mode:
        (tmp_path / "seed" / "data.json").write_text('{"expected":1}')
        v["target"]["include"] = ["solver.py", "data.json"]
        cfg = v["evaluation"]["pairwise"]["config"]
        cfg.pop("paths")
        cfg["sources"] = [
            dict(id="code", path="solver.py", format="text", selector={}),
            dict(id="data", path="data.json", format="json", selector={"path": []}),
        ]
    v["orchestrator"]["operators"]["gate"] = dict(
        use="task_function_gate",
        config=dict(
            function=dict(module="corsi.adapters.benchmark.judge.policy", name="admit"),
            parameters=dict(minimums={"required_pass": 1, "judgment_ready": 1, "coverage": 1}, require_pairwise=True),
        ),
    )
    directory = tmp_path / "run"
    with create_run(normalize_recipe(v, base_dir=tmp_path), run_dir=directory) as run:
        original = run._kernel.pairwise

        def interrupt(*a, **k):
            original(*a, **k)
            raise InterruptedError("after pairwise commit")

        run._kernel.pairwise = interrupt
        with pytest.raises(InterruptedError):
            run.run()
    paths = list((directory / "grading-evidence").rglob("pairwise/*.json"))
    assert len(paths) == 1
    before = paths[0].read_bytes()
    r = json.loads(before)
    assert r["outcome"] == "candidate_win" and r["usage"]["requests"] == 2
    assert r["parent_snapshot_id"] != r["candidate_snapshot_id"]
    if evidence_mode:
        assert {e["id"] for e in r["evidence"]["parent"]} == {"code", "data"}
    with resume_run(directory) as run:
        result = run.run()
        root, child = run.candidates()
    assert child["status"] == "promoted"
    assert result["selected_version"] == child["snapshot_id"]
    assert paths[0].read_bytes() == before
    assert len(list((directory / "grading-evidence").rglob("pairwise/*.json"))) == 1
