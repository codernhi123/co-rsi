# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated OPRO history projection, optimization validation, and recipe policy tests."""

import json
from types import SimpleNamespace

import pytest

from corsi.algorithm.opro.operators.diagnose.opro_history_diagnoser import OPROHistoryDiagnoser
from corsi.algorithm.opro.operators.optimize.opro_text import OPROTextOptimizer
from corsi.application.experiment import load_experiment
from corsi.contracts.interfaces import DiagnoseContext, OptimizeContext
from corsi.contracts.models import DiagnosisReport, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.kernel.state.history import HistoryService
from tests.unit_tests.run.experiment_configurations import write_config

pytestmark = pytest.mark.unit


def test_opro_history_never_dispatches_other_queries(monkeypatch):
    kernel = SimpleNamespace(
        journal={},
        archive=SimpleNamespace(history=lambda: []),
        operators={
            "diagnose": dict(
                module="corsi.algorithm.opro.operators.diagnose.opro_history_diagnoser",
                name="OPROHistoryDiagnoser",
                config=dict(optimization_object=dict(paths=["prompts/custom.md"])),
            )
        },
    )
    history = HistoryService(kernel, proposal_paths=["prompts/custom.md"])
    calls = []
    monkeypatch.setattr(history, "_proposals", lambda request: calls.append(request) or "Train evidence")
    for kind in ("evaluation", "list", "experience", "artifact", "candidates"):
        assert "error" in history.query(dict(kind=kind, evaluation_id="PRIVATE_GATE"))
    assert "error" in history.query(dict(kind="proposals", paths=["runtime/agent.py"]))
    assert "error" in history.query(dict(kind="proposals", paths=["prompts/system.md"]))
    assert not calls
    request = dict(kind="proposals", paths=["prompts/custom.md"], compare_to="train")
    assert history.query(request)["content"] == "Train evidence"
    assert calls == [request]


@pytest.mark.parametrize(
    "direction, expected",
    [
        ("maximize", [2, 3]),
        ("minimize", [2, 1]),
    ],
)
def test_history_top_k_is_presented_worst_to_best_without_model(direction, expected):
    inputs = dict(
        scored_texts=[dict(score=score, texts={"main.md": str(score)}) for score in (3, 1, 2)],
        baseline_texts={"main.md": "Initial"},
        public_train_inputs={"train-1": {"question": "Public question"}},
    )
    rollout = dict(
        conditions_id="condition",
        items=[
            dict(
                task_id="train-1",
                status="graded",
                scores=dict(primary=2),
                calls=[
                    dict(
                        stage="execute",
                        result=dict(
                            output=dict(answer="Public answer", trace="X" * 200000, private_judge="DO_NOT_SEND")
                        ),
                    )
                ],
            )
        ],
    )
    ctx = DiagnoseContext(
        call_id="a",
        config=dict(direction=direction, primary_metric="primary", seed=42),
        inputs=inputs,
    )
    operator = OPROHistoryDiagnoser(history_limit=2, few_shot_size=1)
    view = ScopeView("parent", {"main.md": b"Initial"})
    result = operator.diagnose(view, rollout, ctx)
    assert result == operator.diagnose(view, rollout, ctx)
    data = json.loads(result.summary)
    assert [row["score"] for row in data["history"]] == expected
    assert data["conditions_id"] == "condition"
    assert data["examples"][0]["input"]["question"] == "Public question"
    assert data["examples"][0]["outputs"][0]["answer"] == "Public answer"
    assert "DO_NOT_SEND" not in result.summary
    assert len(result.summary) < 4000


@pytest.mark.parametrize(
    "response",
    [
        '{"main.py":"replacement","main.py":"duplicate"}',
        '{"main.py":"replacement","outside.txt":"unexpected"}',
    ],
)
def test_model_must_return_complete_valid_collection(solver_workspace, monkeypatch, response):
    store, root, scope = solver_workspace
    monkeypatch.setattr("corsi.algorithm.opro.operators.optimize.opro_text.invoke", lambda *_: response)
    diagnosis = DiagnosisReport(root.snapshot_id, json.dumps(dict(baseline_texts={"main.py": "before"})))
    with store.edit(root, scope) as candidate:
        before = candidate.read_bytes("main.py")
        with pytest.raises(InvalidOperatorOutput):
            OPROTextOptimizer("Improve").optimize(candidate, diagnosis, OptimizeContext(call_id="a"))
        assert candidate.read_bytes("main.py") == before


@pytest.mark.usefixtures("local_component_checks")
def test_opro_invalid_history_limit_is_rejected_before_preparation(recipe_config, tmp_path):
    limit = 0
    from corsi.application.native_methods import method_recipe
    from corsi.kernel.recipe import RecipeError, normalize_recipe

    recipe_config["orchestrator"] = method_recipe("opro")["orchestrator"]
    recipe_config["orchestrator"]["operators"]["diagnose"]["config"]["history_limit"] = limit
    with pytest.raises(RecipeError, match="history_limit"):
        normalize_recipe(recipe_config, base_dir=tmp_path)


def test_opro_full_search_uses_official_rounds_and_per_call_deadlines(tmp_path):
    benchmark = "searchqa"
    baseline = load_experiment(
        write_config(tmp_path / "baseline.yaml", benchmark=benchmark, method="opro", mode="baseline")
    )["config"]
    opro = load_experiment(write_config(tmp_path / "opro.yaml", benchmark=benchmark, method="opro"))["config"]
    assert opro["loop"]["total_timeout"] is None
    assert opro["target"] == baseline["target"]
    assert opro["evaluation"]["benchmark"] == baseline["evaluation"]["benchmark"]
    assert opro["evaluation"]["repetitions"] == baseline["evaluation"]["repetitions"]
    assert opro["loop"]["max_attempts"] == 5
    assert opro["orchestrator"]["config"]["candidate_count"] == 4
