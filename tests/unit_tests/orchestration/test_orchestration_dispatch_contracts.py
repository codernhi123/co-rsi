# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated orchestration resume, pairwise gate dispatch, holdout seeds, and registry binding contracts."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.models import FileState
from corsi.kernel.assembly import create_run
from corsi.kernel.evaluation.managed import construct
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.registry import builtin_registry
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.storage.snapshot_store import build_snapshot
from tests.support.advanced_pipeline import advanced_config
from tests.support.pairwise_gate import calls as comparison_calls
from tests.support.pairwise_gate import paired_config
from tests.support.structured_operator_inputs import obj
from tests.unit_tests.kernel.runtime_scenarios import make_kernel


def test_resume_delivered_diagnosis_and_activated_update(tmp_path):
    from corsi.contracts.models import DiagnoseInput, EditTask, FilterInput

    attempt = "learning"
    diagnosis_key = f"{attempt}:diagnose"
    optimize_key = f"{attempt}:optimize"
    activation_key = f"{attempt}:activate"

    def interrupted(label):
        if label == "learning:diagnosed":
            raise InterruptedError("diagnosis committed before delivery")

    kernel, root = make_kernel(tmp_path, checkpoint=interrupted)
    parent = root.snapshot_id
    kernel.journal.event("root", "snapshot_recorded", snapshot=kernel.snapshot_reference(parent))
    ops_log = tmp_path / "ops.log"
    target_log = tmp_path / "eval.log"

    def learn(runtime):
        runtime.start(attempt, parent=parent)
        ops = runtime.resolve_operators()
        report = runtime.rollout(f"{attempt}:rollout", parent, task_ids=("train",), attempt=attempt).report
        diagnosis = runtime.compute(
            diagnosis_key,
            ops["diagnose"],
            role="diagnose",
            slot="diagnose",
            target_snapshot_id=parent,
            request=DiagnoseInput(parent=runtime.state.view(parent), rollout=report),
        )
        runtime.checkpoint("learning:diagnosed")
        candidate_snap, receipt = runtime.edit(
            optimize_key,
            parent,
            ops["optimize"],
            slot="optimize",
            request=EditTask(instruction=diagnosis.summary),
        )
        candidate = candidate_snap.snapshot_id
        from corsi.contracts.models import FileChange

        diff = tuple(FileChange(p, "modified") for p in receipt.changed_paths)
        mutation = {"snapshot_id": candidate, "diff": diff}
        runtime.record_candidate(attempt, parent, mutation, report)
        decision = runtime.compute(
            f"{attempt}:filter",
            ops["filter"],
            role="filter",
            slot="filter",
            target_snapshot_id=candidate,
            request=FilterInput(
                parent=runtime.state.view(parent),
                candidate=runtime.state.view(candidate),
                diff=diff,
                rollout=report,
            ),
        )
        assert decision.accepted
        runtime.retain_update(attempt, parent, candidate, "Learning update")
        runtime.activate(candidate, key=activation_key)
        runtime.checkpoint("learning:activated")
        return candidate

    runtime = OrchestrationRuntime(kernel)
    with pytest.raises(InterruptedError, match="diagnosis committed before delivery"):
        learn(runtime)
    diagnosis = kernel.journal.get(diagnosis_key)
    assert diagnosis is not None
    assert kernel.journal.get(optimize_key) is None
    assert kernel.archive.get(activation_key) is None
    assert runtime.version_state()["current_version"] == parent
    assert runtime.version_state()["selected_version"] is None
    assert ops_log.read_text().splitlines() == ["diagnose"]
    targets = target_log.read_bytes()
    assert targets.splitlines() == [b"execute:train", b"grade:train"]

    def after_activation(label):
        if label == "learning:activated":
            raise InterruptedError("update activated before selection")

    kernel, _ = make_kernel(tmp_path, checkpoint=after_activation)
    runtime = OrchestrationRuntime(kernel)
    with pytest.raises(InterruptedError, match="update activated before selection"):
        learn(runtime)
    assert kernel.journal.get(diagnosis_key) == diagnosis
    assert kernel.journal.get(optimize_key) is not None
    assert ops_log.read_text().splitlines() == ["diagnose", "optimize", "filter"]
    assert target_log.read_bytes() == targets
    activated = kernel.archive.get(activation_key)
    candidate = activated["event"]["snapshot"]["snapshot_id"]
    assert kernel.snapshots.load(candidate).parent_id == parent
    assert runtime.version_state()["current_version"] == candidate
    assert runtime.version_state()["selected_version"] is None

    calls = ops_log.read_bytes()
    kernel, _ = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    assert runtime.version_state()["current_version"] == candidate
    assert runtime.version_state()["selected_version"] is None
    assert learn(runtime) == candidate
    assert kernel.archive.get(activation_key) == activated
    runtime.promote(parent, key="select-root")
    assert runtime.version_state()["current_version"] == candidate
    assert runtime.version_state()["selected_version"] == parent
    result = runtime.finish_selected("finished", [parent], parent)
    kernel, root = make_kernel(tmp_path)
    assert kernel.run(root) == result
    assert ops_log.read_bytes() == calls
    assert target_log.read_bytes() == targets


@pytest.mark.usefixtures("direct_evaluation")
@pytest.mark.parametrize(
    "gate,method,accepted,status",
    [
        ("PairedGate", "decide_paired", False, "rejected_gate"),
        ("retention", "decide", True, "promoted"),
    ],
    ids=["parent-win-rejects", "ordinary-gate-fallback"],
)
def test_parent_win_reaches_the_configured_gate_method(recipe_config, tmp_path, gate, method, accepted, status):
    recipe = normalize_recipe(paired_config(recipe_config, outcome="parent_win", gate=gate), base_dir=tmp_path)
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        kernel = run._kernel
        assert kernel.config["pairwise"]["gate_method"] == method
        parent = kernel.snapshots.load(run.root_id)
        files = dict(parent.files)
        files["solver.py"] = FileState(b"def solve():\n    return 2\n")
        candidate = kernel.snapshots.save(build_snapshot(files, parent=parent))

        runtime = OrchestrationRuntime(kernel)
        attempt = "attempt-0"
        runtime.start(attempt, parent=parent.snapshot_id)
        baseline = runtime.evaluate("baseline", parent.snapshot_id, "val")
        child, parent_report = runtime.gate_reports(
            attempt,
            parent.snapshot_id,
            candidate.snapshot_id,
            parent_report=baseline,
            score_train=False,
        )
        runtime.state.record_scratch(
            f"{attempt}:optimize",
            candidate.snapshot_id,
            base_snapshot_id=parent.snapshot_id,
            origin_parent_id=parent.snapshot_id,
            step_key=attempt,
        )
        from corsi.contracts.models import GateInput

        decision = runtime.compute(
            f"{attempt}:gate",
            runtime.resolve_operators()["gate"],
            role="gate",
            slot="gate",
            target_snapshot_id=candidate.snapshot_id,
            request=GateInput(
                candidate_val=child,
                parent_val=parent_report,
            ),
        )
        assert decision.accepted is accepted
        if method == "decide_paired":
            assert decision.reason == "reject:pairwise=parent_win"
        runtime.conclude_gate(
            attempt,
            parent.snapshot_id,
            candidate.snapshot_id,
            decision,
            (parent_report, child),
            accept=decision.accepted,
        )
        assert runtime.terminal(attempt)["status"] == status
        assert kernel.journal.get(f"{attempt}:pairwise")["report"]["outcome"] == "parent_win"
    (comparison,) = comparison_calls(directory)
    assert comparison["parent"] == parent.snapshot_id
    assert comparison["candidate"] == candidate.snapshot_id
    assert not (tmp_path / "model.jsonl").exists()


@pytest.mark.usefixtures("local_component_checks")
def test_recipe_without_pairwise_keeps_standard_gate_binding(recipe_config, tmp_path):
    recipe = normalize_recipe(advanced_config(recipe_config), base_dir=tmp_path)
    assert "pairwise" not in recipe.config["evaluation"]
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        assert "pairwise" not in run._kernel.config
        gate = run._kernel.config["operators"]["gate"]
        assert gate["name"] == "RetentionCostGate"
        assert run._kernel.journal.get("run") is None
        assert comparison_calls(directory) == []


def test_runtime_propagates_custom_holdouts_to_private_practice():
    runtime = object.__new__(OrchestrationRuntime)
    runtime._kernel = SimpleNamespace(
        config=dict(primary_metric=None, run_seed=0),
        archive=SimpleNamespace(run_id="run"),
        tasks=[
            SimpleNamespace(split=split, public_input=dict(seed=seed))
            for split, seed in [("train", 17), ("val", 401), ("test", 503)]
        ],
    )
    context = runtime.context("attempt-0")
    assert json.loads(context.config["forbidden_practice_seeds"]) == [401, 503]


@pytest.mark.unit
@pytest.mark.parametrize(
    "name,stage,kind",
    [
        ("gepa_reflection", "diagnose", "instruction"),
        ("ace_reflection", "diagnose", "playbook"),
        ("gepa_instruction", "optimize", "instruction"),
        ("ace_playbook", "optimize", "playbook"),
    ],
)
def test_registered_classes_construct_through_public_metadata(name, stage, kind):
    entry = builtin_registry().resolve(stage, name)
    config = dict(optimization_object=obj(kind))
    config.update(components={"instructions": ["main.py"]}) if stage == "diagnose" else config.update(
        objective="Improve"
    )
    instance = construct(dict(module=entry.module, name=entry.implementation, config=config))
    assert instance.optimization_object == obj(kind)
