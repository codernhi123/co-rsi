# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Component response envelopes retain schema, privacy and atomic edit checks."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.diagnose.component_rca import ComponentDiagnose
from corsi.orchestration.operator.optimize.component_rca import ComponentOptimize
from tests.unit_tests.orchestration.common.operators.component_workspace import config, workspace
from tests.unit_tests.orchestration.common.operators.resource_responses import Model, context


def finding(component="code", path="runtime/agent.py"):
    return DiagnosticFinding(
        "Train failure observed",
        "Reusable implementation correction",
        ("train-1",),
        (path,),
        (component,),
        "",
    )


def test_native_diagnosis_uses_mapping_keys_and_complete_json_envelopes(tmp_path):
    envelope = "json_fence"
    store, root, scope = workspace(tmp_path)
    body = json.dumps(
        dict(
            summary="Train observation",
            findings=[
                dict(
                    observation="Wrong Train answer",
                    hypothesis="Improve reusable reasoning",
                    task_ids=["train-1"],
                    paths=["runtime/agent.py"],
                    components=["code"],
                    insufficient_evidence="",
                )
            ],
        )
    )
    reply = body if envelope == "plain" else ("```json\n" if envelope == "json_fence" else "```\n") + body + "\n```"
    model, recorded = Model([reply]), {}
    rollout = dict(
        split="train",
        snapshot_id=root.snapshot_id,
        items=[dict(task_id="train-1", status="graded", scores=dict(correct=0), calls=[])],
    )
    diagnosis = ComponentDiagnose(**config()).diagnose(store.view(root, scope), rollout, context(model, recorded))
    assert diagnosis.findings[0].components == ("code",)
    sent = model.requests[0]["messages"][0]["content"]
    assert 'exact component name from: ["code", "config", "tool"]' in sent
    assert "not file paths" in sent
    assert len(model.requests) == 1
    assert ("diagnosis-envelope" in recorded) == (envelope != "plain")
    assert recorded["diagnosis-input"]["messages"][0]["content"] in sent


@pytest.mark.parametrize("bad", ["private_task", "duplicate_key"])
def test_native_diagnosis_envelope_does_not_repair_invalid_references_or_json(tmp_path, bad):
    store, root, scope = workspace(tmp_path)
    item = dict(
        observation="Train observation",
        hypothesis="Reusable correction",
        task_ids=["train-1"],
        paths=["runtime/agent.py"],
        components=["code"],
        insufficient_evidence="",
    )
    if bad == "path_component":
        item["components"] = ["runtime/agent.py"]
    if bad == "unknown_component":
        item["components"] = ["invented"]
    if bad == "private_task":
        item["task_ids"] = ["private-test"]
    body = json.dumps(dict(summary="Train observation", findings=[item]))
    if bad == "prose":
        body = "Here is the answer:\n" + body
    if bad == "duplicate_key":
        body = body.replace('"summary":', '"summary":"duplicate","summary":', 1)
    reply = "```json\n" + body + "\n```"
    model = Model([reply])
    rollout = dict(
        split="train",
        snapshot_id=root.snapshot_id,
        items=[dict(task_id="train-1", status="graded", scores=dict(correct=0), calls=[])],
    )
    with pytest.raises(ValueError):
        ComponentDiagnose(**config()).diagnose(store.view(root, scope), rollout, context(model, {}))
    assert len(model.requests) == 1


def test_a_targeted_patch_is_bounded_and_atomic(tmp_path):
    fence = "```json"
    store, root, scope = workspace(tmp_path)
    operations = [dict(op="write", path="runtime/agent.py", content="answer = 'new'\n")]
    body = json.dumps(dict(operations=operations))
    model, recorded = Model([f"{fence}\n{body}\n```"]), {}
    ctx = context(model, recorded)
    ctx.history = (SimpleNamespace(reason="GATE_PRIVATE_FEEDBACK"),)
    with store.edit(root, scope) as candidate:
        diagnosis = DiagnosisReport(root.snapshot_id, "Train diagnosis", (finding(),))
        ComponentOptimize(**config(edit_budget=4)).optimize(candidate, diagnosis, ctx)
        assert candidate.read_bytes("runtime/agent.py") == b"answer = 'new'\n"

    (request,) = model.requests
    data = json.loads(request["messages"][1]["content"])
    assert data["targets"] == ["runtime/agent.py"] and data["history"] == []
    assert "GATE_PRIVATE_FEEDBACK" not in json.dumps(request)
    assert json.loads(recorded["mutation-response"]["content"]) == {"operations": operations}
    assert recorded["patch-envelope"] == {"kind": "complete_json_fence"}


@pytest.mark.parametrize(
    ("bad", "error_type", "reason"),
    [
        pytest.param("duplicate_key", ValueError, "Duplicate JSON key", id="duplicate_key"),
        pytest.param(
            "wrong_schema",
            InvalidOperatorOutput,
            "containing only an operations list",
            id="wrong_schema",
        ),
    ],
)
def test_patch_envelope_does_not_repair_invalid_output(tmp_path, bad, error_type, reason):
    store, root, scope = workspace(tmp_path)
    body = json.dumps(dict(operations=[dict(op="write", path="runtime/agent.py", content="changed")]))
    if bad == "prose":
        body = "Here is a patch:\n" + body
    if bad == "duplicate_key":
        body = '{"operations":[],"operations":[]}'
    if bad == "broken":
        body = '{"operations":['
    if bad == "wrong_schema":
        body = '{"edits":[]}'
    reply = "```json\n" + body + "\n```"
    if bad == "trailing":
        reply += "\nextra prose"
    model = Model([reply])
    with store.edit(root, scope) as candidate:
        with pytest.raises(error_type, match=reason):
            ComponentOptimize(**config()).optimize(
                candidate,
                DiagnosisReport(root.snapshot_id, "Train", (finding(),)),
                context(model, {}),
            )
        assert candidate.read_bytes("runtime/agent.py") == b"answer = 'old'\n"
    assert len(model.requests) == 1
