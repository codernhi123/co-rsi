# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reuse A's component operators through native protocol and resource scopes."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.contracts.validation import InvalidOperatorOutput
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


@pytest.mark.parametrize(
    ("kind", "error_type", "reason"),
    [
        pytest.param("legal", None, None, id="legal"),
        pytest.param(
            "readonly",
            InvalidOperatorOutput,
            "exceeds selected editable component paths",
            id="readonly",
        ),
    ],
)
def test_a_targeted_patch_is_bounded_and_atomic(tmp_path, kind, error_type, reason):
    store, root, scope = workspace(tmp_path)
    operations = [dict(op="write", path="runtime/agent.py", content="answer = 'new'\n")]
    findings = [finding()]
    if kind == "readonly":
        operations.append(dict(op="write", path="prompts/system.md", content="not permitted"))
    elif kind == "budget":
        operations.append(dict(op="write", path="runtime/agent.py", content="again"))
    elif kind == "config":
        findings.append(finding("config", "agent.yaml"))
        operations.append(dict(op="write", path="agent.yaml", content="max_turns: 999\n"))
    model, recorded = Model([json.dumps(dict(operations=operations))]), {}
    ctx = context(model, recorded)
    ctx.history = (SimpleNamespace(reason="GATE_PRIVATE_FEEDBACK"),)
    with store.edit(root, scope) as candidate:
        operator = ComponentOptimize(**config(edit_budget=1 if kind == "budget" else 4))
        diagnosis = DiagnosisReport(root.snapshot_id, "Train diagnosis", tuple(findings))
        if kind == "legal":
            operator.optimize(candidate, diagnosis, ctx)
            assert candidate.read_bytes("runtime/agent.py") == b"answer = 'new'\n"
            data = json.loads(model.requests[0]["messages"][1]["content"])
            assert data["targets"] == ["runtime/agent.py"] and data["history"] == []
        else:
            with pytest.raises(error_type, match=reason):
                operator.optimize(candidate, diagnosis, ctx)
            assert candidate.read_bytes("runtime/agent.py") == b"answer = 'old'\n"
        assert "GATE_PRIVATE_FEEDBACK" not in json.dumps(model.requests)
        assert len(model.requests) == 1
        assert json.loads(recorded["mutation-response"]["content"]) == {"operations": operations}
        assert "patch-envelope" not in recorded


def test_empty_diagnosis_is_no_change_without_model_call(tmp_path):
    store, root, scope = workspace(tmp_path)
    model, recorded = Model([]), {}
    with store.edit(root, scope) as candidate:
        ComponentOptimize(**config()).optimize(
            candidate,
            DiagnosisReport(root.snapshot_id, "No grounded changes"),
            context(model, recorded),
        )
        assert candidate.read_bytes("runtime/agent.py") == b"answer = 'old'\n"
    assert not model.requests and "component-no-change" in recorded


def test_module_paths_can_declare_new_files_and_budget_preserves_batch(tmp_path):
    store, root, scope = workspace(tmp_path)
    options = config(modules={"new_tool": ["tools/new.py"]})
    operator = ComponentOptimize(**options)
    assert operator.mapping([]) == {"new_tool": ["tools/new.py"]}
    reply = json.dumps(dict(operations=[dict(op="write", path="tools/new.py", content="value = 42\n")]))
    with store.edit(root, scope) as candidate:
        operator.optimize(
            candidate,
            DiagnosisReport(root.snapshot_id, "Train", (finding("new_tool"),)),
            context(Model([reply]), {}),
        )
        assert candidate.read_bytes("tools/new.py") == b"value = 42\n"
