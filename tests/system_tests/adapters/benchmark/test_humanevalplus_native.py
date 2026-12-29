"""Opt-in Docker integration: managed evaluation and completed-result recovery."""

import json
import os

import pytest

from corsi.adapters.benchmark.humanevalplus.official import ScoringError, evaluate_solution
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe

pytestmark = pytest.mark.skipif(
    not os.environ.get("CORSI_TEST_EVALPLUS_IMAGE"), reason="Requires prepared local EvalPlus image"
)


def row():
    return dict(
        task_id="HumanEval/0",
        prompt='def f(x):\n    """Return x."""\n',
        canonical_solution="    return x\n",
        entry_point="f",
        base_input=[[1]],
        plus_input=[[0], [2]],
        atol=0,
    )


@pytest.mark.parametrize(
    "source,expected,hybrid",
    [
        ("def f(x):\n    return x\n", 1, False),
        ("def f(x):\n    return 1\n", 0, False),
        ("def f(x):\n    return x\n", 1, True),
        ("def f(x):\n    return 1\n", 0, True),
    ],
    ids=["native-pass", "native-fail", "hybrid-pass", "hybrid-fail"],
)
@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.live_env
def test_native_managed_evaluation_and_resume(recipe_config, tmp_path, source, expected, hybrid):
    data = tmp_path / "data.jsonl"
    data.write_text(json.dumps(row()) + "\n")
    (tmp_path / "seed" / "HumanEval_0.py").write_text(source)
    value = recipe_config
    value["target"]["include"] = ["HumanEval_0.py"]
    value["target"]["adapter"] = dict(module="examples.humanevalplus_judge.src.target", name="CodeFilesTarget")
    value["scope"]["editable"] = ["HumanEval_0.py"]
    value["evaluation"]["benchmark"] = dict(
        module="corsi.adapters.benchmark.humanevalplus.benchmark",
        name="HumanEvalPlus",
        config=dict(dataset=str(data), task_ids=["HumanEval/0"], image=os.environ["CORSI_TEST_EVALPLUS_IMAGE"]),
    )
    value["evaluation"]["primary_metric"] = "correct"
    if hybrid:
        checks = tmp_path / "checks.json"
        checks.write_text(
            json.dumps(
                [
                    dict(
                        plan=dict(
                            task_id="HumanEval/0",
                            requirements="Provide function f",
                            checks=[
                                dict(
                                    id="entry",
                                    source="Provide function f",
                                    method="contains",
                                    evidence=["code"],
                                    required=True,
                                    weight=1,
                                    params={"text": "def f("},
                                    feedback=True,
                                )
                            ],
                        ),
                        split="val",
                        evidence=[
                            dict(id="code", source="answer", name="answer", format="text", selector={}, public=True)
                        ],
                        references={},
                    )
                ]
            )
        )
        native = value["evaluation"]["benchmark"]
        value["evaluation"]["benchmark"] = dict(
            module="corsi.adapters.benchmark.hybrid.benchmark",
            name="HybridBenchmark",
            config=dict(native=native, checks={"manifest": str(checks)}, native_requirements={"correct": 1}),
        )
        value["evaluation"]["primary_metric"] = "native.correct"
    value["evaluation"]["grading_timeout"] = 150
    value["loop"]["max_attempts"] = 0
    value["worker"] = None
    recipe = normalize_recipe(value, base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        result = run.evaluate(run.root_id, "val", evaluation_id="native-val")
        assert result["complete"] is True
        assert result["metrics"]["native.correct" if hybrid else "correct"] == expected
        if hybrid:
            assert result["metrics"]["native_pass"] == expected
            assert result["metrics"]["checks.quality_lower_bound"] == 1
            assert len(list((directory / "grading-evidence").rglob("hybrid/*.json"))) == 1
    reports = list((directory / "grading-evidence").rglob("humanevalplus/*.json"))
    assert len(reports) == 1
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in reports}
    with resume_run(directory) as run:
        assert run.evaluate(run.root_id, "val", evaluation_id="native-val") == result
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in reports} == before


@pytest.mark.live_env
def test_whole_task_timeout_does_not_produce_false_correctness():
    with pytest.raises(ScoringError):
        evaluate_solution(
            row(), "def f(x):\n    while True: pass\n", image=os.environ["CORSI_TEST_EVALPLUS_IMAGE"], timeout=13
        )


@pytest.mark.live_env
def test_candidate_cannot_read_private_test_payload():
    source = (
        "def f(x):\n    import json\n    return json.load(open('/input/request.json'))['row']['plus_input'][0][0]\n"
    )
    outcome = evaluate_solution(row(), source, image=os.environ["CORSI_TEST_EVALPLUS_IMAGE"], timeout=30)
    assert outcome["scores"]["correct"] == 0
    assert outcome["report"]["suites"]["plus"]["passed"] == 0
