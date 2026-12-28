# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed orthogonal call identity, map_ops, and retention evidence contracts."""

import pytest

from corsi.contracts.models import (
    Decision,
    DiagnosisReport,
    DiagnosticFinding,
    OpSpec,
    SelectInput,
    VersionSummary,
)
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.unit_tests.kernel.runtime_scenarios import Operators, make_kernel, spec


def test_compute_reuses_committed_result(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    req = SelectInput(versions=(VersionSummary(root.snapshot_id),))
    runtime.start("attempt-0")
    first = runtime.compute(
        "attempt-0:select",
        kernel.operators["select"],
        role="select",
        slot="select",
        request=req,
    )
    second = runtime.compute(
        "attempt-0:select",
        kernel.operators["select"],
        role="select",
        slot="select",
        request=req,
    )
    assert second == first
    assert (tmp_path / "ops.log").read_text().splitlines() == ["select"]


def test_map_ops_checks_keys_and_preserves_order(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    sel_spec = kernel.operators["select"]
    specs = [
        OpSpec(
            key=f"select-{i}",
            operator=sel_spec,
            request=SelectInput(versions=(VersionSummary(root.snapshot_id),)),
            slot="select",
            role="select",
            config_override={"slot": i},
        )
        for i in range(2)
    ]
    results = runtime.map_ops("paired", specs)
    assert [r.key for r in results] == ["select-0", "select-1"]
    assert all(not r.failed and r.value.parent_id == root.snapshot_id for r in results)


def test_map_ops_preserves_partial_success(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    sel_spec = kernel.operators["select"]
    specs = [
        OpSpec(
            key="good-0",
            operator=sel_spec,
            request=SelectInput(versions=(VersionSummary(root.snapshot_id),)),
            slot="select",
            role="select",
        ),
        OpSpec(
            key="bad-1",
            operator=sel_spec,
            request=SelectInput(versions=()),
            slot="select",
            role="select",
        ),
        OpSpec(
            key="good-2",
            operator=sel_spec,
            request=SelectInput(versions=(VersionSummary(root.snapshot_id),)),
            slot="select",
            role="select",
        ),
    ]
    results = runtime.map_ops("partial", specs)
    assert [r.key for r in results] == ["good-0", "bad-1", "good-2"]
    assert [r.failed for r in results] == [False, True, False]
    assert results[0].value.parent_id == results[2].value.parent_id == root.snapshot_id


def test_saved_state_is_immutable(tmp_path):
    kernel, _ = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    value = {"candidates": ["a"], "next": "gate"}
    assert runtime.load_state("round-0") is None
    runtime.save_state(key="round-0", value=value)
    value["candidates"].append("b")
    assert runtime.load_state("round-0")["candidates"] == ["a"]
    with pytest.raises(ValueError, match="identity conflict"):
        runtime.save_state(key="round-0", value=value)


def test_guardrail_cannot_supply_formal_adoption_evidence(tmp_path):
    kernel, _ = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    decision = Decision(True, "screening passed")
    kernel.journal.put("attempt-0:gate", dict(value=encode(decision)))
    kernel.journal.put("call:attempt-0:gate:identity", dict(role="guardrail"))
    with pytest.raises(ValueError, match="formal Gate"):
        runtime.conclude_gate("attempt-0", "parent", "candidate", decision, (), accept=True)
    assert kernel.archive.accepted_versions() == []


@pytest.mark.parametrize("action_name", ["activate", "promote"])
def test_unretained_candidate_cannot_be_activated_or_promoted(tmp_path, action_name):
    kernel, _ = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    with pytest.raises(ValueError, match="retention decision"):
        getattr(runtime, action_name)("unretained", key="candidate:decision")
    assert kernel.archive.accepted_versions() == []


@pytest.mark.parametrize("status", ["promoted", "admitted", "updated"])
def test_finish_attempt_rejects_unretained_terminal_status(tmp_path, status):
    kernel, _ = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    with pytest.raises(ValueError, match="evidence check"):
        runtime.finish_attempt("attempt-0", status, "unchecked", candidate="unretained")
    assert runtime.terminal("attempt-0") is None


def test_generic_terminal_and_final_selection_cannot_bypass_retention(tmp_path):
    kernel, _ = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    with pytest.raises(ValueError, match="retention decision"):
        runtime.finish_selected("done", ["unretained"], "unretained")
    with pytest.raises(ValueError, match="recorded mutation"):
        runtime.retain_update("attempt-0", "parent", "unretained", "unchecked")
    assert runtime.terminal("attempt-0") is None
    assert runtime.load_record("run:finished") is None


def test_changed_report_cannot_be_used_as_recorded_evidence(tmp_path):
    from copy import deepcopy

    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    report = runtime.evaluate("evidence", root.snapshot_id, "val")
    runtime.require_recorded_report(report)
    changed = deepcopy(report)
    changed["metrics"]["score"] = 999
    with pytest.raises(InvalidEvaluationResult, match="recorded evaluation"):
        runtime.require_recorded_report(changed)


def test_manual_report_cannot_supply_evolution_decision_evidence(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    report = runtime.evaluate("manual-evidence", root.snapshot_id, "val", invocation="manual")
    with pytest.raises(InvalidEvaluationResult, match="Manual evaluation"):
        runtime.require_recorded_report(report)


@pytest.mark.parametrize(
    "error,complete,reason",
    [
        pytest.param("injected diagnostic error", True, "Worker failed", id="worker-error"),
        pytest.param(None, False, "usage incomplete", id="incomplete-usage"),
    ],
)
def test_rejected_native_diagnosis_receipt_is_recorded(error, complete, reason):
    from types import SimpleNamespace

    from corsi.orchestration.worker_capability import invoke_worker

    receipt = dict(
        output='{"summary":"Valid diagnosis text","findings":[]}',
        records=[],
        error=error,
        agent_usage=dict(complete=complete, call_count=1),
    )
    artifacts = {}
    requests = []

    async def invoke(**request):
        requests.append(request)
        return receipt

    ctx = SimpleNamespace(llm=SimpleNamespace(invoke=invoke), record=artifacts.__setitem__)
    with pytest.raises(InvalidOperatorOutput, match=reason):
        invoke_worker(ctx, "diagnosis-response")
    assert requests == [{}]
    assert artifacts["diagnosis-response"] == receipt
    assert reason in artifacts["diagnosis-response-error"]["reason"]


@pytest.mark.usefixtures("direct_evaluation")
def test_managed_diagnose_preserves_each_finding(tmp_path):
    from corsi.contracts.models import DiagnoseInput

    kernel, root = make_kernel(tmp_path)
    log = tmp_path / "ops.log"
    kernel.operators["diagnose"] = dict(spec("MultiAngleDiagnoser", log), module=__name__)
    runtime = OrchestrationRuntime(kernel)
    attempt = "attempt-0"
    runtime.start(attempt)
    report = runtime.evaluate("diagnostic-input", root.snapshot_id, "train")

    key = f"{attempt}:diagnose"
    req = DiagnoseInput(parent=runtime.state.view(root.snapshot_id), rollout=report)
    diagnosis = runtime.compute(
        key,
        kernel.operators["diagnose"],
        role="diagnose",
        slot="diagnose",
        target_snapshot_id=root.snapshot_id,
        request=req,
    )

    assert diagnosis == DiagnosisReport(
        root.snapshot_id,
        "Three angles",
        (
            DiagnosticFinding("Observation 0", "Hypothesis 0", ("train",), ("main.py",), (), ""),
            DiagnosticFinding("Observation 1", "Hypothesis 1", ("train",), ("main.py",), (), ""),
            DiagnosticFinding("Observation 2", "Hypothesis 2", ("train",), ("main.py",), (), ""),
        ),
    )
    reopened, _ = make_kernel(tmp_path)
    reopened.operators["diagnose"] = kernel.operators["diagnose"]
    runtime = OrchestrationRuntime(reopened)
    assert (
        runtime.compute(
            key,
            reopened.operators["diagnose"],
            role="diagnose",
            slot="diagnose",
            target_snapshot_id=root.snapshot_id,
            request=req,
        )
        == diagnosis
    )
    assert log.read_text().splitlines() == ["diagnose"]


class MultiAngleDiagnoser(Operators):
    def diagnose(self, parent, rollout, ctx):
        self.record("diagnose")
        task_ids = tuple(item["task_id"] for item in rollout["items"])
        findings = tuple(
            DiagnosticFinding(
                f"Observation {angle}",
                f"Hypothesis {angle}",
                task_ids,
                ("main.py",),
                (),
                "",
            )
            for angle in range(3)
        )
        return DiagnosisReport(parent.snapshot_id, "Three angles", findings)


def test_finish_attempt_no_change_can_opt_out_of_parent_evaluation(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    runtime.start("attempt-0", parent=root.snapshot_id)
    with pytest.raises(InvalidEvaluationResult, match="Validation report"):
        runtime.finish_attempt("attempt-0", "no_change", "default requires parent evidence", parent=root.snapshot_id)
    assert runtime.terminal("attempt-0") is None

    runtime.finish_attempt(
        "attempt-0",
        "no_change",
        "reflection only",
        parent=root.snapshot_id,
        require_parent_evaluation=False,
    )
    terminal = runtime.terminal("attempt-0")
    assert terminal["status"] == "no_change"
    assert terminal["parent"]["snapshot_id"] == root.snapshot_id
    assert "candidate" not in terminal
    assert "evaluation_refs" not in terminal
