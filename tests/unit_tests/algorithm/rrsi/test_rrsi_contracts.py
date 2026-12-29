# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated RRSI measurement, screening, proposal, and recipe policy tests."""

import json
from types import SimpleNamespace

import pytest

from corsi.algorithm.rrsi.operators._rrsi import REJECTION_REASON_LIMIT, judge, measurement, validate_edits
from corsi.algorithm.rrsi.operators.filter.rrsi_critic import RRSICritic
from corsi.algorithm.rrsi.operators.optimize.rrsi_patch import RRSIPatch, experience_history
from corsi.algorithm.rrsi.orchestrator import _rejected_edits
from corsi.contracts.models import (
    CandidateRecord,
    DecisionSummary,
    DiagnosisReport,
    DiagnosticFinding,
    FileChange,
    OperatorContext,
    ScopeView,
)
from corsi.orchestration.operator.optimize.direct_llm_patch import FileOperationError
from tests.support.paths import PROJECT
from tests.unit_tests.algorithm.rrsi.policy_cases import Model, Workspace, config, report

pytestmark = pytest.mark.unit
EXPERIMENTS_ROOT = PROJECT / "experiments"


def _m(s, c=100):
    return dict(score=s, cost=c, cost_unit="token")


def test_score_floor_cannot_be_compensated_by_savings():
    c = config(w_s=0, w_c=1)
    assert judge(_m(0.799, 80), _m(0.8), 0.8, 0.02, 0, c)["accepted"]
    result = judge(_m(0.77, 1), _m(0.799, 80), 0.8, 0.02, 0, c)
    assert not result["accepted"] and result["reason"] == "score_floor"
    assert not judge(_m(0.8, 110), _m(0.8), 0.8, 0.02, 0, c)["accepted"]
    assert not judge(_m(0.8, 100), _m(0.8), 0.8, 0.02, 0, c)["accepted"]


def test_gain_and_within_band_rules_have_distinct_boundaries():
    c = config(beta0=0.1, beta1=1, w_s=0, w_c=1)
    assert judge(_m(0.9, 120), _m(0.7), 0.7, 0.02, 0, c)["accepted"]
    assert not judge(_m(0.9, 140), _m(0.7), 0.7, 0.02, 0, c)["accepted"]
    with pytest.raises(ValueError, match="positive"):
        judge(_m(0.9), _m(0.7, 0), 0.7, 0.02, 0, c)
    with pytest.raises(ValueError, match="units"):
        judge(dict(_m(0.9), cost_unit="second"), _m(0.7), 0.7, 0.02, 0, c)


def test_zero_cost_is_recorded_but_cannot_become_the_next_parent():
    c = config()
    zero = measurement(report(metrics=dict(score=0.7, tokens=0)), c, "score", "maximize")
    assert zero["cost"] == 0
    verdict = judge(zero, _m(0.5), 0.5, 0.02, 0, c)
    assert verdict["accepted"] is False
    assert verdict["reason"] == "nonpositive_candidate_cost"
    assert verdict["delta_cost"] == -1
    assert judge(_m(0.6, 100), _m(0.5), 0.5, 0.02, 0, c)["accepted"]
    assert judge(_m(0.8, 70), _m(0.6, 100), 0.6, 0.02, 0, c)["accepted"]


@pytest.mark.parametrize(
    "change",
    [
        dict(items=[dict(status="failure_scored")]),
    ],
)
def test_missing_or_failed_cost_is_not_a_cheap_measurement(change):
    with pytest.raises(ValueError):
        measurement(report(**change), config(), "score", "maximize")


def test_normal_screening_rejections_record_bound_public_feedback():
    mode = "critic"
    path = "main.py" if mode == "syntax" else "prompts/system.md"
    before = b"pass\n" if mode == "syntax" else b"general instruction"
    after = b"def broken(" if mode == "syntax" else b"forbidden fixture instruction"
    parent = ScopeView("parent", {path: before})
    candidate = ScopeView("candidate", {path: after})
    edit = dict(
        component="prompt",
        hypothesis="one general mechanism",
        operation=dict(op="replace", path=path, old_text=before.decode(), new_text=after.decode()),
    )
    feedback = dict(edit_budget=1, components={"prompt": [path]}, untried=["prompt"])
    artifacts = {}
    reason = " \n" + "r" * (REJECTION_REASON_LIMIT + 50) + "\n"
    answer = json.dumps(dict(accept=False, reason=reason, components=[]))
    ctx = OperatorContext(
        call_id="attempt",
        config=dict(
            rrsi_feedback=json.dumps(feedback),
            mutation_metadata=json.dumps(dict(schema="corsi.rrsi.proposal.v1", parent_id="parent", edits=[edit])),
        ),
        llm=Model(answer if mode == "critic" else RuntimeError("No model call expected")),
        record=artifacts.__setitem__,
    )
    critic = RRSICritic(deny_patterns=["forbidden"] if mode == "domain" else [])
    decision = critic.check(parent, candidate, (FileChange(path, "modified"),), {}, ctx)
    assert decision.accepted is False
    receipt = artifacts.get("filter-metadata")
    assert isinstance(receipt, dict), "Missing filter-metadata record"
    assert receipt["schema"] == "corsi.rrsi.screen.v1"
    assert receipt["parent_id"] == "parent" and receipt["candidate_id"] == "candidate"
    assert receipt["accepted"] is False and receipt["components"] == []
    assert 0 < len(receipt["reason"]) <= REJECTION_REASON_LIMIT
    if mode == "critic":
        assert receipt["reason"] == "r" * REJECTION_REASON_LIMIT
        assert receipt["reason_truncated"] is True
        assert json.loads(decision.reason)["reason"] == reason
    else:
        assert "rrsi-critic-input" not in artifacts


def test_rejected_edit_projection_rejects_other_candidate_evidence():
    edit = dict(
        component="prompt",
        hypothesis="public hypothesis",
        operation=dict(op="replace", path="prompts/system.md", old_text="a", new_text="b"),
    )
    proposal = dict(schema="corsi.rrsi.proposal.v1", parent_id="parent", edits=[edit])
    screen = dict(
        schema="corsi.rrsi.screen.v1",
        parent_id="parent",
        candidate_id="other",
        accepted=False,
        components=[],
        reason="public reason",
        reason_truncated=False,
    )

    class Evidence:
        @staticmethod
        def artifact(call_key, name, *, max_bytes=None):
            return proposal if call_key.endswith(":optimize") else screen

    feedback = dict(edit_budget=1, components={"prompt": ["prompts/**"]}, untried=["prompt"])
    with pytest.raises(ValueError, match="identity"):
        _rejected_edits(Evidence(), "attempt", "parent", "candidate", feedback)
    screen["candidate_id"] = "candidate"
    edits, rejection = _rejected_edits(Evidence(), "attempt", "parent", "candidate", feedback)
    assert edits == [edit]
    assert rejection == dict(stage="filter", reason="public reason", reason_truncated=False)


def test_domain_rules_inspect_plus_prefixed_added_text_before_model_calls():
    content = "+++ prompts/forbidden.md"
    path = "prompts/system.md"
    edit = dict(
        component="prompt",
        hypothesis="one general mechanism",
        operation=dict(op="replace", path=path, old_text="original", new_text=content),
    )
    artifacts = {}
    ctx = OperatorContext(
        call_id="attempt",
        config=dict(
            rrsi_feedback=json.dumps(dict(edit_budget=1, components={"prompt": [path]}, untried=[])),
            mutation_metadata=json.dumps(dict(schema="corsi.rrsi.proposal.v1", parent_id="parent", edits=[edit])),
        ),
        llm=Model(RuntimeError("Domain rejection must not call the model")),
        record=artifacts.__setitem__,
    )
    decision = RRSICritic(deny_patterns=["forbidden"]).check(
        ScopeView("parent", {path: b"original"}),
        ScopeView("candidate", {path: content.encode()}),
        (FileChange(path, "modified"),),
        {},
        ctx,
    )
    assert decision.accepted is False
    receipt = artifacts.get("filter-metadata")
    assert isinstance(receipt, dict), "Missing filter-metadata record"
    assert receipt.get("accepted") is False
    assert "rrsi-critic-input" not in artifacts


def test_visible_binary_files_are_explicitly_omitted_without_allowing_text_rewrites():
    write_binary = True
    class BinaryWorkspace(Workspace):
        def __init__(self):
            super().__init__()
            self.files["reference.bin"] = b"\xff\xfe\x00"

        def access(self, path):
            return "readonly" if path == "reference.bin" else "editable"

    workspace, artifacts = BinaryWorkspace(), {}
    edit = dict(
        component="reference" if write_binary else "prompt",
        hypothesis="one mechanism",
        operation=dict(op="write", path="reference.bin", content="replacement")
        if write_binary
        else dict(
            op="replace",
            path="prompts/system.md",
            old_text="general instruction",
            new_text="improved instruction",
        ),
    )
    feedback = dict(
        edit_budget=1,
        components={"prompt": ["prompts/**"], "reference": ["reference.bin"]},
        untried=[],
    )
    ctx = OperatorContext(
        call_id="attempt",
        config={"rrsi_feedback": json.dumps(feedback)},
        llm=Model(json.dumps(dict(edits=[edit]))),
        record=artifacts.__setitem__,
    )
    if write_binary:
        with pytest.raises(FileOperationError, match="utf-8"):
            RRSIPatch("objective").optimize(workspace, DiagnosisReport("parent", "Train evidence"), ctx)
        assert "mutation-metadata" not in artifacts
    else:
        RRSIPatch("objective").optimize(workspace, DiagnosisReport("parent", "Train evidence"), ctx)
        assert workspace.files["prompts/system.md"] == b"improved instruction"
        assert artifacts["mutation-metadata"]["edits"] == [edit]
    payload = json.loads(artifacts["rrsi-proposal-input"]["messages"][1]["content"])
    assert next(f for f in payload["files"] if f["path"] == "reference.bin") == dict(
        path="reference.bin", access="readonly", omitted="not UTF-8"
    )
    assert workspace.files["reference.bin"] == b"\xff\xfe\x00"


def _prepared_rrsi_critic_candidate():
    workspace = Workspace()
    parent = ScopeView("parent", workspace.files)
    feedback = dict(edit_budget=1, components={"prompt": ["prompts/**"]}, untried=["prompt"])
    edit = dict(
        component="prompt",
        hypothesis="general verification procedure",
        operation=dict(
            op="replace",
            path="prompts/system.md",
            old_text="general instruction",
            new_text="improved instruction",
        ),
    )
    artifacts = {}
    ctx = OperatorContext(
        call_id="attempt",
        config={"rrsi_feedback": json.dumps(feedback)},
        llm=Model(json.dumps(dict(edits=[edit]))),
        record=artifacts.__setitem__,
    )
    RRSIPatch("improve reliability").optimize(workspace, DiagnosisReport("parent", "train only"), ctx)
    candidate = ScopeView("child", workspace.files)
    mutation_metadata = artifacts.get("mutation-metadata")
    assert isinstance(mutation_metadata, dict), "Missing mutation-metadata record"
    options = dict(
        rrsi_feedback=json.dumps(feedback),
        mutation_metadata=json.dumps(mutation_metadata),
    )
    diff = (FileChange("prompts/system.md", "modified"),)
    return workspace, parent, candidate, diff, options, artifacts


def test_patch_and_critic_bind_manifest_to_actual_candidate():
    workspace, parent, candidate, diff, options, artifacts = _prepared_rrsi_critic_candidate()
    assert workspace.files["prompts/system.md"] == b"improved instruction"
    verdict = json.dumps(dict(accept=True, reason="one general mechanism", components=["prompt"]))
    guard = OperatorContext(call_id="attempt", config=options, llm=Model(verdict), record=artifacts.__setitem__)
    assert RRSICritic().check(parent, candidate, diff, {}, guard).accepted
    filter_metadata = artifacts.get("filter-metadata")
    assert isinstance(filter_metadata, dict), "Missing filter-metadata record"
    assert filter_metadata.get("candidate_id") == "child"
    hidden = ScopeView("other", {"prompts/system.md": b"undeclared instruction"})
    with pytest.raises(ValueError, match="differs"):
        RRSICritic().check(parent, hidden, diff, {}, guard)


@pytest.mark.parametrize(
    ("invalid", "expected_exc"),
    [
        ("partial JSON", ValueError),
        (RuntimeError("provider disconnected"), RuntimeError),
    ],
)
def test_critic_rejects_invalid_model_responses(invalid, expected_exc):
    _, parent, candidate, diff, options, artifacts = _prepared_rrsi_critic_candidate()
    guard = OperatorContext(call_id="attempt", config=options, llm=Model(invalid), record=artifacts.__setitem__)
    with pytest.raises(expected_exc):
        RRSICritic().check(parent, candidate, diff, {}, guard)


def test_complete_review_limit_and_reserved_slots_are_enforced_before_calls():
    feedback = dict(
        edit_budget=1,
        components={"prompt": ["prompts/**"]},
        untried=["prompt"],
        reserved_exploration=True,
    )
    with pytest.raises(ValueError, match="Reserved"):
        validate_edits([], feedback)
    calls = []

    class CountingModel:
        async def invoke(self, **kwargs):
            calls.append(kwargs)
            return '{"edits": []}'

    ctx = OperatorContext(
        call_id="test",
        config={"rrsi_feedback": json.dumps(feedback)},
        llm=CountingModel(),
        record=lambda *_: None,
    )
    with pytest.raises(ValueError, match="complete-review"):
        RRSIPatch("objective", max_input_chars=10).optimize(Workspace(), DiagnosisReport("parent", "train"), ctx)
    assert calls == []


def test_proposer_receives_full_findings_without_losing_plain_summary():
    structured = True
    calls = []

    class RecordingModel:
        async def invoke(self, *, messages):
            calls.append(messages)
            return '{"edits": []}'

    finding = DiagnosticFinding(
        "Train task failed its check",
        "Verify intermediate results",
        ("train",),
        ("prompts/system.md",),
        ("prompt",),
        "No causal trace available",
    )
    findings = (finding,) if structured else ()
    diagnosis = DiagnosisReport("parent", "Plain summary remains available", findings)
    feedback = dict(edit_budget=1, components={"prompt": ["prompts/**"]}, untried=["prompt"])
    artifacts = {}
    ctx = OperatorContext(
        call_id="attempt",
        config={"rrsi_feedback": json.dumps(feedback)},
        llm=RecordingModel(),
        record=artifacts.__setitem__,
    )
    RRSIPatch("improve reliability").optimize(Workspace(), diagnosis, ctx)
    payload = json.loads(calls[0][1]["content"])
    assert payload["diagnosis"] == diagnosis.summary
    assert "experience_history" not in payload
    expected = (
        [
            dict(
                observation=finding.observation,
                hypothesis=finding.hypothesis,
                task_ids=["train"],
                paths=["prompts/system.md"],
                components=["prompt"],
                insufficient_evidence="No causal trace available",
            )
        ]
        if structured
        else []
    )
    assert payload["findings"] == expected
    proposal_input = artifacts.get("rrsi-proposal-input")
    assert isinstance(proposal_input, dict), "Missing rrsi-proposal-input record"
    assert proposal_input.get("messages") == calls[0]
    assert diagnosis.findings == findings


def test_proposer_receives_only_bounded_gate_experience_projection():
    calls = []

    class RecordingModel:
        async def invoke(self, *, messages):
            calls.append(messages)
            return '{"edits": []}'

    records = tuple(
        dict(
            attempt_id=f"attempt-{index}",
            parent_id="parent",
            candidate_id="child",
            status="rejected_gate",
            tasks=[{"question": "private task text"}],
            summary="untrusted task details",
            evidence={"path": "private/evidence"},
            evaluations=[
                dict(
                    evaluation_id=f"attempt-{index}:candidate-val",
                    split="val",
                    metrics={"score": 0.7},
                    complete=True,
                    coverage=1,
                    conditions_id="conditions",
                ),
                dict(evaluation_id="test-audit", split="test", metrics={"answer": 123}),
            ],
        )
        for index in range(43)
    )
    candidate_records = tuple(
        CandidateRecord(
            snapshot_id=f"child-{index}",
            base_snapshot_id="parent",
            origin_parent_id="parent",
            step_key=f"attempt-{index}",
            tier="scratch",
            outcome="rejected_by_gate",
            intent="private intent text",
            train_task_scores={"train-1": 0.1},
            gate_summary=DecisionSummary(
                slot="gate", accepted=False, action="reject", reason="private gate reason"
            ),
        )
        for index in range(43)
    )
    feedback = dict(edit_budget=1, components={"prompt": ["prompts/**"]}, untried=["prompt"])
    ctx = OperatorContext(
        call_id="attempt",
        config={"rrsi_feedback": json.dumps(feedback)},
        state=SimpleNamespace(records=lambda: candidate_records),
        llm=RecordingModel(),
        record=lambda *_: None,
    )
    RRSIPatch("improve reliability").optimize(Workspace(), DiagnosisReport("parent", "train"), ctx)
    payload = json.loads(calls[0][1]["content"])
    rec_history = payload["experience_history"]
    assert rec_history["total"] == 43 and rec_history["omitted"] == 3
    assert len(rec_history["records"]) == 40
    assert rec_history["records"][0] == {
        "attempt_id": "attempt-3",
        "parent_id": "parent",
        "candidate_id": "child-3",
        "status": "rejected_by_gate",
        "gate_accepted": False,
    }
    rec_visible = json.dumps(rec_history)
    assert "private intent text" not in rec_visible
    assert "train-1" not in rec_visible
    assert "private gate reason" not in rec_visible
    history = experience_history(records)
    assert history["total"] == 43 and history["omitted"] == 3
    assert len(history["records"]) == 40 and history["records"][0]["attempt_id"] == "attempt-3"
    assert "evaluations" not in history["records"][0]
    assert history["records"][0]["gate_accepted"] is False
    visible = json.dumps(history)
    private_values = (
        "private task text",
        "untrusted task details",
        "private/evidence",
        "test-audit",
        "answer",
        '"metrics"',
        "0.7",
    )
    assert all(secret not in visible for secret in private_values)


def test_rrsi_critic_and_patch_standalone_generic_fallback():
    from corsi.contracts.models import EditTask, FilterInput

    workspace = Workspace()
    records = {}
    patch_ctx = OperatorContext(
        call_id="generic-opt",
        config={},
        llm=Model(
            json.dumps(
                {
                    "operations": [
                        {
                            "op": "replace",
                            "path": "prompts/system.md",
                            "old_text": "general instruction",
                            "new_text": "verify intermediate steps",
                        }
                    ]
                }
            )
        ),
        record=records.__setitem__,
    )
    receipt = RRSIPatch("improve reliability").edit(
        workspace,
        EditTask(focus_paths=("prompts/system.md",), instruction="Add verification step"),
        patch_ctx,
    )
    assert workspace.files["prompts/system.md"] == b"verify intermediate steps"
    assert receipt.summary

    parent = ScopeView("parent", {"prompts/system.md": b"general instruction"})
    candidate = ScopeView("child", {"prompts/system.md": b"verify intermediate steps"})
    critic_records = {}
    critic_ctx = OperatorContext(
        call_id="generic-filter",
        config={},
        llm=Model(json.dumps({"accept": True, "reason": "Clean reusable verification step"})),
        record=critic_records.__setitem__,
    )
    decision = RRSICritic().run(
        FilterInput(
            parent=parent,
            candidate=candidate,
            diff=(FileChange("prompts/system.md", "modified"),),
            intent="Add verification step",
            rollout={"split": "train", "metrics": {"score": 0.5}},
        ),
        critic_ctx,
    )
    assert decision.accepted is True
    assert "Clean reusable" in decision.reason

    reject_records = {}
    reject_ctx = OperatorContext(
        call_id="generic-filter-reject",
        config={},
        llm=Model(json.dumps({"accept": False, "reason": "Overfits task answer"})),
        record=reject_records.__setitem__,
    )
    rejected = RRSICritic().run(
        FilterInput(
            parent=parent,
            candidate=candidate,
            diff=(FileChange("prompts/system.md", "modified"),),
            intent="Add answer",
        ),
        reject_ctx,
    )
    assert rejected.accepted is False
    assert "Overfits" in rejected.reason
