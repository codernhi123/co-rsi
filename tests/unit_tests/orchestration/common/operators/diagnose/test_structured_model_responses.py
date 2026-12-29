# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared structured operators consume complete text without hiding usage failures."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.models import OperatorContext, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.diagnose.structured_rca_diagnoser import StructuredRCADiagnoser
from corsi.orchestration.operator.shared.structured_prompt import invoke
from tests.support.rollout_report import report
from tests.support.worker_receipts import ReceiptModel, complete_receipt

pytestmark = pytest.mark.unit


def test_structured_diagnosis_reads_supported_response_shapes():
    shape = "native"
    finding = dict(
        observation="Train task did not meet the target",
        hypothesis="Use an explicit verification step",
        task_ids=["t0"],
        paths=["main.py"],
        components=["solver"],
        insufficient_evidence="No causal trace",
    )
    content = json.dumps(dict(summary="Investigate the implementation", findings=[finding]))
    response = {
        "string": content,
        "content": SimpleNamespace(content=content),
        "native": complete_receipt(content),
    }[shape]
    model, artifacts = ReceiptModel(response), {}
    ctx = OperatorContext(call_id="a", llm=model, record=artifacts.__setitem__)
    result = StructuredRCADiagnoser({"solver": ["main.py"]}).diagnose(
        ScopeView("parent", {"main.py": b"code"}), report(), ctx
    )
    assert result.findings[0].hypothesis == finding["hypothesis"]
    assert result.findings[0].insufficient_evidence == "No causal trace"
    (effective,) = [
        value["messages"] for key, value in artifacts.items() if key.startswith("diagnosis-effective-input-")
    ]
    original = artifacts["diagnosis-input"]["messages"]
    assert effective == model.calls[0]["messages"]
    assert effective[0]["content"].startswith(original[0]["content"])
    assert "Exact final diagnosis contract" in effective[0]["content"]
    assert effective[1] == original[1]
    if shape == "native":
        assert artifacts["diagnosis-response"] == response
    else:
        assert artifacts["diagnosis-response"]["content"] == content


@pytest.mark.parametrize(
    "fault",
    [
        "incomplete",
        "truncated",
    ],
)
def test_invalid_response_never_becomes_a_successful_diagnosis(fault):
    content = '{"summary":"looks valid","findings":[]}'
    response = complete_receipt(content)
    if fault == "incomplete":
        response["agent_usage"]["complete"] = False
    else:
        response = SimpleNamespace(content=content, finish_reason="length")
    artifacts = {}
    ctx = OperatorContext(call_id="a", llm=ReceiptModel(response), record=artifacts.__setitem__)
    with pytest.raises(InvalidOperatorOutput):
        invoke(ctx, "diagnosis", "fixture", {})
    assert "diagnosis-response" in artifacts
    if isinstance(response, dict):
        assert artifacts.get("diagnosis-response") == response


def test_provider_failure_preserves_error_and_original_exception():
    failure = RuntimeError("local injected failure")
    artifacts = {}
    ctx = OperatorContext(call_id="a", llm=ReceiptModel(failure), record=artifacts.__setitem__)
    with pytest.raises(RuntimeError, match="local injected failure") as caught:
        invoke(ctx, "diagnosis", "fixture", {})
    assert caught.value is failure
    error = artifacts.get("diagnosis-error")
    assert isinstance(error, dict), "Missing diagnosis-error record"
    assert error.get("kind") == "RuntimeError"


@pytest.mark.parametrize(
    ("fault", "path_name"),
    [
        ("success", "structured_prompt"),
        ("success", "worker_text"),
        ("success", "ask_resource_worker"),
        ("child_failure", "structured_prompt"),
        ("child_failure", "worker_text"),
        ("child_failure", "ask_resource_worker"),
    ],
)
def test_worker_receipt_decision_and_artifacts_agree_between_operator_paths(fault, path_name):
    import asyncio

    from corsi.orchestration.worker_capability import WorkerText, ask_resource_worker

    response = complete_receipt("valid-looking text")
    expected = None
    if fault == "child_failure":
        response["records"][0]["error"] = "subrecord failure"
        expected = "Resource Worker failed: subrecord failure"

    paths = {
        "structured_prompt": lambda ctx: invoke(ctx, "diagnosis", "fixture", {}),
        "worker_text": lambda ctx: asyncio.run(WorkerText(ctx).invoke(messages=[])).content,
        "ask_resource_worker": lambda ctx: ask_resource_worker(ctx, "fixture")["output"],
    }
    artifacts = {}
    ctx = OperatorContext(call_id="test", llm=ReceiptModel(response), record=artifacts.__setitem__)
    if expected:
        with pytest.raises(InvalidOperatorOutput, match=expected):
            paths[path_name](ctx)
        assert any(item.get("reason", "").startswith(expected) for item in artifacts.values())
    else:
        assert paths[path_name](ctx) == "valid-looking text"
    evidence = response if isinstance(response, dict) else vars(response)
    assert evidence in artifacts.values()


def test_gepa_diagnosis_child_failure_writes_raw_and_error_artifacts(tmp_path):
    from corsi.algorithm.gepa.operators.diagnose.gepa_reflection_diagnoser import GEPAReflectionDiagnoser
    from corsi.kernel.dispatch.worker_model import WorkerArtifacts

    response = complete_receipt('{"summary":"valid-looking","findings":[]}')
    response["records"] = [{"error": "native child failed"}]
    execution = tmp_path / "execution"
    execution.mkdir()
    ctx = OperatorContext(call_id="a", llm=ReceiptModel(response), record=WorkerArtifacts(execution))
    path = "prompts/system.md"
    diagnoser = GEPAReflectionDiagnoser(
        components={"instruction": [path]},
        optimization_object={"kind": "instruction", "paths": [path]},
    )
    reason = "Resource Worker failed: native child failed"
    with pytest.raises(InvalidOperatorOutput, match=reason):
        diagnoser.diagnose(ScopeView("parent", {path: b"root"}), report("parent"), ctx)
    assert json.loads((execution / "artifacts/diagnosis-response.json").read_text()) == response
    assert json.loads((execution / "artifacts/diagnosis-error.json").read_text())["reason"] == reason
