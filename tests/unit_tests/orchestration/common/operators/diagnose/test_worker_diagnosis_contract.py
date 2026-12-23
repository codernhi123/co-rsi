# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit diagnosis requests distinguish resource references from trace paths."""

import asyncio
import json
from copy import deepcopy
from dataclasses import fields
from types import SimpleNamespace

import pytest

from corsi.contracts.models import DiagnosticFinding
from corsi.orchestration.operator.diagnose.llm_diagnoser import PROMPT_TEMPLATE, parse_diagnosis
from corsi.orchestration.operator.diagnose.prompt_templates import DIAGNOSIS_REQUEST
from corsi.orchestration.operator.diagnose.worker_prompt import invoke
from corsi.orchestration.operator.shared.structured_prompt import invoke as invoke_structured_prompt
from corsi.orchestration.worker_capability import WorkerText
from tests.unit_tests.orchestration.common.operators.resource_responses import Model, context


def request():
    data = dict(
        files={"prompts/system.md": "Read evidence"},
        components={"instruction": ["prompts/system.md"]},
        rollout=dict(split="train", items=[dict(task_id="train-1", trace="agent-outputs/log.json")]),
    )
    return [dict(role="system", content=PROMPT_TEMPLATE), dict(role="user", content=json.dumps(data))]


def test_effective_request_has_complete_schema_and_current_reference_allowlists():
    projected = True
    messages = request()
    if projected:
        data = json.loads(messages[1]["content"])
        del data["rollout"]["split"]
        messages[1]["content"] = json.dumps(data)
    original = deepcopy(messages)
    model, records = Model(['{"summary":"No supported change","findings":[]}']), {}
    result = invoke(
        context(model, records),
        "diagnosis",
        messages[0]["content"],
        json.loads(messages[1]["content"]),
        finding_type=DiagnosticFinding,
    )
    sent = model.requests[0]["messages"]
    assert messages == original
    system = sent[0]["content"]
    assert "including components even when empty" in system
    assert "never execution logs" in system
    example, _ = json.JSONDecoder().raw_decode(system.split("## Exact final diagnosis contract\nReturn ", 1)[1])
    assert list(example["findings"][0]) == [field.name for field in fields(DiagnosticFinding)]
    allowed = json.loads(system.splitlines()[-1])
    assert allowed == dict(paths=["prompts/system.md"], components=["instruction"], task_ids=["train-1"])
    assert sent[1] == messages[1]
    effective = [value for key, value in records.items() if key.startswith("diagnosis-effective-input-")]
    assert effective == [dict(messages=sent)]
    assert len(model.requests) == 1
    assert result == '{"summary":"No supported change","findings":[]}'


@pytest.mark.parametrize("bad", ["trace_path", "private_task"])
def test_invalid_model_output_still_fails_without_repair_or_retry(bad):
    finding = dict(
        observation="Wrong answer",
        hypothesis="Reason more carefully",
        task_ids=["train-1"],
        paths=["prompts/system.md"],
        components=["instruction"],
        insufficient_evidence="",
    )
    if bad == "trace_path":
        finding["paths"].append("agent-outputs/log.json")
    else:
        finding["task_ids"] = ["sealed-1"]
    body = json.dumps(dict(summary="Train diagnosis", findings=[finding]))
    model = Model([body])
    data = json.loads(request()[1]["content"])
    reply = invoke(context(model, {}), "diagnosis", PROMPT_TEMPLATE, data, finding_type=DiagnosticFinding)
    with pytest.raises(ValueError):
        parse_diagnosis(
            reply,
            SimpleNamespace(snapshot_id="parent", files={"prompts/system.md": b""}),
            dict(items=[dict(task_id="train-1")]),
            {"instruction": []},
        )
    assert reply == body
    assert len(model.requests) == 1


@pytest.mark.parametrize("kind", ["private_split", "quoted_instruction", "direct_base_template", "malformed_rollout"])
def test_unrelated_requests_are_not_augmented(kind):
    messages = request()
    if kind == "private_split":
        data = json.loads(messages[1]["content"])
        data["rollout"]["split"] = "test"
        messages[1]["content"] = json.dumps(data)
    elif kind == "quoted_instruction":
        messages[0]["content"] = f"Explain this example output instruction: {DIAGNOSIS_REQUEST}"
    elif kind == "malformed_rollout":
        data = json.loads(messages[1]["content"])
        data["rollout"] = []
        messages[1]["content"] = json.dumps(data)
    model, records = Model(["unchanged"]), {}
    asyncio.run(WorkerText(context(model, records)).invoke(messages=messages))
    assert model.requests[0]["messages"] is messages
    assert not any(key.startswith("diagnosis-effective-input-") for key in records)


@pytest.mark.parametrize("rollout", [[], {"split": "test", "items": []}, {"items": [{}]}])
def test_explicit_diagnosis_rejects_invalid_rollout_before_delivery(rollout):
    data = json.loads(request()[1]["content"])
    data["rollout"] = rollout
    model, records = Model([]), {}

    with pytest.raises(ValueError, match="public Train"):
        invoke(context(model, records), "diagnosis", PROMPT_TEMPLATE, data, finding_type=DiagnosticFinding)

    assert model.requests == []
    assert not records


def test_structured_prompt_does_not_infer_diagnosis_from_quoted_instruction():
    data = json.loads(request()[1]["content"])
    template = f"Explain the quoted instruction: {DIAGNOSIS_REQUEST}"
    response = '```json\n{"summary":"Audit only","findings":[]}\n```'
    model, records = Model([response]), {}

    assert invoke_structured_prompt(context(model, records), "audit", template, data) == response

    sent = model.requests[0]["messages"]
    assert sent[0] == dict(role="system", content=template)
    assert not any(key.startswith("diagnosis-") for key in records)
