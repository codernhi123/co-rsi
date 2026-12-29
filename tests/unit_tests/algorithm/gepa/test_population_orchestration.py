# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA population budget, screening and terminal version selection."""

from types import SimpleNamespace

import pytest

from corsi.algorithm.gepa.config import normalize_population
from corsi.algorithm.gepa.orchestrator import PopulationOrchestrator
from corsi.contracts.models import OperatorContext, VersionSummary
from tests.unit_tests.orchestration.orchestration_script import scripted_runtime

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "perfect,guard,gate",
    [
        (True, True, True),
        (False, False, True),
    ],
)
def test_population_attempt_decisions(perfect, guard, gate):
    rt = scripted_runtime(guard=guard, gate=gate)
    rt.tasks = [SimpleNamespace(split="train", task_id="t", public_input={})]
    rt.config = {
        "primary_metric": "score",
        "operators": {"optimize": {"config": {"optimization_object": {"paths": ["prompt"]}}}},
    }
    report = {
        "items": [{"task_id": "t", "status": "graded", "scores": {"score": 1 if perfect else 0}}],
        "conditions": {"tasks": [("t", "id")]},
    }
    responses = {
        "select": SimpleNamespace(parent_id="root"),
        "rollout": report,
        "diagnose": object(),
        "optimize": (SimpleNamespace(snapshot_id="child"), SimpleNamespace(tool_artifacts=())),
        "filter": SimpleNamespace(accepted=guard, reason="guard"),
        "gate": SimpleNamespace(accepted=gate, reason="gate"),
    }

    def compute_response(key, op, **kwargs):
        response = responses.get(op)
        assert response is not None, f"Unexpected compute operator: {op}"
        return response

    def edit_response(key, parent, op, **kwargs):
        return responses["optimize"]

    rt.compute.side_effect = compute_response
    rt.edit.side_effect = edit_response
    config = normalize_population({})
    PopulationOrchestrator().attempt(rt, "attempt-0", ["root"], (), 0, config)
    calls = [c.args[1] for c in rt.compute.call_args_list]
    if perfect:
        assert calls == ["select", "rollout"]
        assert rt.finish_attempt.call_args.args[2] == "perfect_minibatch"
    elif not guard:
        assert calls[-1] == "filter"
        rt.evaluate.assert_not_called()
    else:
        assert calls == ["select", "rollout", "diagnose", "filter", "gate"]
        assert rt.edit.call_count == 1
        assert rt.conclude_gate.call_args.kwargs == {"accept": gate, "admission": True}
    rt.evaluate.assert_not_called()
    if perfect or not guard:
        rt.conclude_gate.assert_not_called()


def test_population_budget_only_blocks_new_rounds():
    started, scored, expected_rounds = False, 4, 0
    rt = scripted_runtime()
    rt.max_attempts = 10
    rt.tasks = [SimpleNamespace(split="train", task_id="train", public_input={}), SimpleNamespace(split="val")]
    rt.config = {"evaluation_options": {}, "primary_metric": "score"}
    rt.started.side_effect = lambda attempt: started and attempt == "attempt-0"
    terminal = {}
    rt.terminal.side_effect = terminal.get
    rt.metric_calls.side_effect = lambda: scored
    rt.validation_report.return_value = {
        "evaluation_id": "validation",
        "conditions": {"metrics": {"score": {"direction": "maximize"}}},
    }
    records = {}
    rt.record.side_effect = records.__setitem__
    rt.load_record.side_effect = records.__getitem__
    call = rt.compute.side_effect

    def score(key, operator, **kwargs):
        nonlocal scored
        if operator == "filter":
            scored = 4
        if operator == "gate":
            assert scored == 4
            scored += 2
        return call(key, operator, **kwargs)

    def admit(attempt, parent, candidate, *args, **kwargs):
        terminal[attempt] = {
            "status": "admitted",
            "parent": {"snapshot_id": parent},
            "candidate": {"snapshot_id": candidate},
        }

    rt.compute.side_effect = score
    rt.conclude_gate.side_effect = admit
    config = normalize_population(dict(max_metric_calls=4, skip_perfect_score=False))
    PopulationOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config=config))

    assert rt.start.call_count == rt.conclude_gate.call_count == expected_rounds
    assert list(terminal) == (["attempt-0"] if expected_rounds else [])
    if expected_rounds:
        rt.start.assert_called_once_with("attempt-0")
    else:
        rt.compute.assert_not_called()
        rt.edit.assert_not_called()
    assert rt.finish_selected.call_args.args == ("metric_budget", ["root"], "root")
    assert rt.finish_selected.call_args.kwargs["metric_calls"] == (6 if expected_rounds else 4)
    assert len(rt.finish_selected.call_args.kwargs["population"]) == 1 + expected_rounds


def test_population_diagnosis_child_failure_never_dispatches_optimize(tmp_path):
    from corsi.contracts.validation import InvalidOperatorOutput
    from corsi.orchestration.runtime import OrchestrationRuntime
    from tests.unit_tests.kernel.runtime_scenarios import make_kernel

    kernel, root = make_kernel(tmp_path)
    actual = OrchestrationRuntime(kernel)
    rt = scripted_runtime()
    rt.max_attempts = 10
    rt.start.side_effect = actual.start
    rt.register_parent.side_effect = actual.register_parent
    rt.terminal.side_effect = actual.terminal
    rt.fail.side_effect = actual.fail
    rt.tasks = [SimpleNamespace(split="train", task_id="train", public_input={}), SimpleNamespace(split="val")]
    rt.config = {"evaluation_options": {}, "primary_metric": "score"}
    rt.metric_calls.return_value = 3
    rt.validation_report.return_value = {
        "evaluation_id": "validation",
        "conditions": {"metrics": {"score": {"direction": "maximize"}}},
    }
    records = {}
    rt.record.side_effect = records.__setitem__
    rt.load_record.side_effect = records.__getitem__
    call = rt.compute.side_effect
    reason = "Resource Worker failed: native child failed"

    def dispatch(key, operator, **kwargs):
        if operator == "select":
            return SimpleNamespace(parent_id=root.snapshot_id)
        if operator == "diagnose":
            kernel.active_stage = "diagnose"
            raise InvalidOperatorOutput(reason)
        return call(key, operator, **kwargs)

    rt.compute.side_effect = dispatch
    rt.max_attempts = 1
    config = normalize_population(dict(skip_perfect_score=False))
    PopulationOrchestrator().run(SimpleNamespace(runtime=rt, root=root.snapshot_id, config=config))

    assert [c.args[1] for c in rt.compute.call_args_list] == ["select", "rollout", "diagnose"]
    rt.edit.assert_not_called()
    rt.fail.assert_called_once_with("attempt-0", reason)
    event = kernel.archive.get("attempt-0:terminal")["event"]
    assert (event["status"], event["stage"], event["reason"]) == ("failed", "diagnose", reason)
    assert event["parent"]["snapshot_id"] == root.snapshot_id
    assert kernel.journal.get("call:attempt-0:optimize:identity") is None
    rt.gate_reports.assert_not_called()
    assert rt.finish_selected.call_args.args == ("attempt_limit", [root.snapshot_id], root.snapshot_id)


def test_population_propagates_stop_from_filter_without_rejection_or_gate():
    reason = "budget_exhausted"
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    rt = scripted_runtime()
    rt.max_attempts = 10
    rt.tasks = [SimpleNamespace(split="train", task_id="train", public_input={}), SimpleNamespace(split="val")]
    rt.config = {"evaluation_options": {}, "primary_metric": "score"}
    rt.terminal.return_value = None
    rt.metric_calls.return_value = 4
    rt.validation_report.return_value = {
        "evaluation_id": "validation",
        "conditions": {"metrics": {"score": {"direction": "maximize"}}},
    }
    records = {}
    rt.record.side_effect = records.__setitem__
    rt.load_record.side_effect = records.__getitem__
    call = rt.compute.side_effect

    def dispatch(key, operator, **kwargs):
        if operator == "filter":
            raise BudgetExhausted(reason)
        return call(key, operator, **kwargs)

    rt.compute.side_effect = dispatch
    config = normalize_population(dict(max_metric_calls=10, skip_perfect_score=False))
    PopulationOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config=config))

    assert [entry.args[1] for entry in rt.compute.call_args_list] == [
        "select",
        "rollout",
        "diagnose",
        "filter",
    ]
    assert rt.edit.call_count == 1
    rt.gate_reports.assert_not_called()
    rt.conclude_gate.assert_not_called()
    rt.finish_attempt.assert_not_called()
    rt.fail.assert_not_called()
    rt.promote.assert_called_once_with("root", key="population:promotion")
    assert rt.finish_selected.call_args.args == (reason, ["root"], "root")


def test_population_keeps_specialists_and_promotes_only_at_end():
    from corsi.algorithm.gepa.operators.gate.population_admission_gate import PopulationAdmissionGate
    from corsi.algorithm.gepa.operators.select.gepa_pareto_selector import GEPAParetoSelector

    rt = scripted_runtime()
    rt.max_attempts = 10
    rt.tasks = [
        SimpleNamespace(split="train", task_id="train", public_input={"input": "question"}),
        SimpleNamespace(split="val"),
        SimpleNamespace(split="val"),
    ]
    rt.config = {"evaluation_options": {}, "primary_metric": "score"}
    rt.context.side_effect = lambda attempt: OperatorContext(
        call_id=attempt, config={"direction": "maximize", "primary_metric": "score"}
    )
    scores = {"root": (1, 0), "specialist": (0, 0.8), "best": (1, 1)}

    def report(snapshot):
        mean = sum(scores[snapshot]) / 2
        return {
            "complete": True,
            "split": "val",
            "metrics": {"score": mean},
            "evaluation_id": f"validation:{snapshot}",
            "conditions": {"metrics": {"score": {"direction": "maximize"}}},
        }

    def versions(ids):
        return tuple(
            VersionSummary(
                snapshot,
                val_score=report(snapshot)["metrics"]["score"],
                per_task=dict(zip(("g0", "g1"), scores[snapshot], strict=True)),
                conditions_id="formal-val",
            )
            for snapshot in ids
        )

    rt.versions.side_effect = versions
    rt.validation_report.side_effect = report
    rt.gate_reports.side_effect = lambda attempt, parent, candidate, **kwargs: (
        report(candidate),
        kwargs["parent_report"],
    )
    terminal, records = {}, {}
    rt.terminal.side_effect = terminal.get
    rt.record.side_effect = records.__setitem__
    rt.load_record.side_effect = records.__getitem__
    rt.metric_calls.side_effect = lambda: 2 + 4 * len(terminal)
    selection_inputs, mutations = [], []
    dispatch = rt.compute.side_effect

    def compute(key, operator, *, request, config_override=None, **kwargs):
        if operator == "select":
            selection_inputs.append(tuple(v.snapshot_id for v in request.versions))
            ctx = OperatorContext(
                call_id=key,
                config={**(config_override or {}), "direction": "maximize", "primary_metric": "score"},
            )
            return GEPAParetoSelector().select(request.versions, request.history, ctx)
        if operator == "gate":
            ctx = OperatorContext(call_id=key, config={"direction": "maximize", "primary_metric": "score"})
            return PopulationAdmissionGate().decide(request.candidate_val, request.parent_val, ctx)
        return dispatch(key, operator, request=request, config_override=config_override, **kwargs)

    def edit(key, parent, operator, **kwargs):
        attempt = key.split(":", 1)[0]
        candidate = {"attempt-0": "specialist", "attempt-1": "best"}[attempt]
        mutations.append((parent, candidate))
        return SimpleNamespace(snapshot_id=candidate), SimpleNamespace(tool_artifacts=())

    def conclude(attempt, parent, candidate, decision, reports, *, accept, admission):
        assert admission and accept and decision.accepted
        rt.promote.assert_not_called()
        terminal[attempt] = {
            "status": "admitted",
            "parent": {"snapshot_id": parent},
            "candidate": {"snapshot_id": candidate},
        }

    rt.compute.side_effect = compute
    rt.edit.side_effect = edit
    rt.conclude_gate.side_effect = conclude
    config = normalize_population(dict(seed=43, max_metric_calls=10, skip_perfect_score=False))
    PopulationOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config=config))

    assert selection_inputs == [("root",), ("root", "specialist")]
    assert mutations == [("root", "specialist"), ("specialist", "best")]
    assert [entry.args[:2] for entry in rt.gate_reports.call_args_list] == [
        ("attempt-0", "root"),
        ("attempt-1", "specialist"),
    ] or [entry.args[:3] for entry in rt.gate_reports.call_args_list] == [
        ("attempt-0", "root", "specialist"),
        ("attempt-1", "specialist", "best"),
    ]
    for entry in rt.compute.call_args_list:
        if entry.args[1] == "diagnose":
            assert entry.kwargs["config_override"]["train_inputs"] == '{"train": {"input": "question"}}'
    assert list(terminal) == ["attempt-0", "attempt-1"]
    assert [p["score"] for p in records["population:finished"]["population"]] == [0.5, 0.4, 1]
    rt.promote.assert_called_once_with("best", key="population:promotion")
    assert rt.finish_selected.call_args.args == ("metric_budget", ["best"], "best")
    assert rt.finish_selected.call_args.kwargs["selected_evaluation"] == "validation:best"
