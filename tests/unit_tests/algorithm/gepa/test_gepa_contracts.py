# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated GEPA operator, selection, and budget contracts."""

import json

import pytest

from corsi.algorithm.gepa.config import budget, normalize_population
from corsi.algorithm.gepa.operators.diagnose.gepa_reflection_diagnoser import GEPAReflectionDiagnoser
from corsi.algorithm.gepa.operators.optimize.gepa_instruction_mutator import GEPAInstructionMutator
from corsi.algorithm.gepa.operators.rollout.gepa_minibatch_sampler import GEPAMinibatchSampler
from corsi.algorithm.gepa.operators.select.gepa_pareto_selector import GEPAParetoSelector
from corsi.contracts.models import DiagnosisReport, OperatorContext, ScopeView, TrainTask, VersionSummary
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.configuration import ConfigurationError
from tests.support.rollout_report import report
from tests.support.structured_operator_inputs import Model, obj

pytestmark = pytest.mark.unit


def test_invalid_diagnosis_object_fails_before_model():
    dc, mc, kind = GEPAReflectionDiagnoser, GEPAInstructionMutator, "instruction"
    model = Model()
    with pytest.raises(InvalidOperatorOutput):
        dc({"instructions": ["main.py"]}, obj(kind)).diagnose(
            ScopeView("p", {}),
            report(),
            OperatorContext(call_id="a", llm=model, record=lambda *a: None),
        )
    assert model.messages == []
    wrong_kind = "instruction" if kind == "playbook" else "playbook"
    with pytest.raises(ConfigurationError):
        dc({"instructions": ["main.py"]}, obj(wrong_kind))
    with pytest.raises(ConfigurationError):
        mc("Improve", obj(wrong_kind))


def test_empty_findings_skips_call_but_still_checks_resource(solver_workspace):
    store, root, scope = solver_workspace
    model = Model()
    with store.edit(root, scope) as candidate:
        GEPAInstructionMutator("Improve", obj()).optimize(
            candidate,
            DiagnosisReport("p", "No evidence"),
            OperatorContext(call_id="a", llm=model, record=lambda *a: None),
        )
    assert model.messages == []


def test_specialist_selection_and_stable_best_tie():
    versions = (
        VersionSummary("root", 0.5, conditions_id="c", per_task={"a": 1, "b": 0}),
        VersionSummary("specialist", 0.4, conditions_id="c", per_task={"a": 0, "b": 0.8}),
    )
    config = normalize_population({})
    ctx = OperatorContext(call_id="a", config=dict(direction="maximize", population=json.dumps(config), seed=44))
    assert GEPAParetoSelector().select(versions, (), ctx).parent_id == "specialist"
    config["candidate_selection_strategy"] = "current_best"
    ctx = OperatorContext(call_id="a", config=dict(direction="maximize", population=json.dumps(config), seed=44))
    assert GEPAParetoSelector().select(versions, (), ctx).parent_id == "root"


def test_defaults_budget_and_padded_epoch():
    config = normalize_population({})
    assert budget(config, 6, 3) == (100, 9, None)
    config["num_epochs"] = 1
    tasks = tuple(TrainTask(str(i), "") for i in range(6))
    plans = [
        GEPAMinibatchSampler()
        .plan_rollout(
            None,
            tasks,
            (),
            OperatorContext(call_id="a", config=dict(population=json.dumps(config), step=i)),
        )
        .task_ids
        for i in range(3)
    ]
    assert len(plans) == 3 and all(len(p) == 3 for p in plans)
    assert set(plans[0]) | set(plans[1]) == {str(i) for i in range(6)}
    with pytest.raises(ValueError):
        normalize_population(dict(use_merge=True))


def test_full_pool_iterations_follow_epochs_and_reject_max_iterations():
    with pytest.raises(ConfigurationError):
        normalize_population(dict(max_iterations=3))
    config = normalize_population(dict(num_epochs=1))
    assert budget(config, 10, 20) == (124, 26, 4)


@pytest.mark.parametrize("count", [1, 2, 5, 6, 7, 8, 9, 10, 12])
def test_minibatch_schedule_pads_without_extra_or_short_batches(count):
    config = normalize_population(dict(num_epochs=1, reflection_minibatch_size=3))
    size = min(3, count)
    assert budget(config, count, 2)[2] == (count + size - 1) // size
    tasks = tuple(TrainTask(str(i), "") for i in range(count))
    plans = [
        GEPAMinibatchSampler()
        .plan_rollout(
            None,
            tasks,
            (),
            OperatorContext(call_id="a", config=dict(population=json.dumps(config), step=i)),
        )
        .task_ids
        for i in range((count + size - 1) // size)
    ]
    assert all(len(plan) == size and len(set(plan)) == size for plan in plans)
    assert set().union(*plans) == {str(i) for i in range(count)}


def test_minibatch_sampler_standalone_prioritizes_hard_tasks_and_is_deterministic():
    from types import SimpleNamespace

    from corsi.contracts.models import RolloutInput

    tasks = tuple(TrainTask(f"t{i}", "") for i in range(5))
    record = SimpleNamespace(train_task_scores={"t0": 1.0, "t1": 0.0, "t2": 0.5, "t3": 0.0, "t4": 1.0})
    state = SimpleNamespace(record=lambda snap_id: record if snap_id == "p0" else None)
    sampler = GEPAMinibatchSampler(minibatch_size=2, seed=7)
    ctx = OperatorContext(call_id="c", config={"step": 0}, state=state)
    first = sampler.run(RolloutInput(parent_id="p0", tasks=tasks), ctx).task_ids
    second = sampler.run(RolloutInput(parent_id="p0", tasks=tasks), ctx).task_ids
    assert first == second
    assert set(first) == {"t1", "t3"}

    # Without state, picks deterministically using own seed
    stateless_ctx = OperatorContext(call_id="c", config={"step": 0})
    a = sampler.run(RolloutInput(parent_id="p0", tasks=tasks), stateless_ctx).task_ids
    b = sampler.run(RolloutInput(parent_id="p0", tasks=tasks), stateless_ctx).task_ids
    assert a == b and len(a) == 2
