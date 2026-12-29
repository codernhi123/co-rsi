# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Worker receipt outcomes agree across the managed invocation paths."""

import asyncio
from types import SimpleNamespace

import pytest

from corsi.contracts.models import OperatorContext
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.shared.structured_prompt import invoke
from tests.support.worker_receipts import ReceiptModel, complete_receipt

pytestmark = pytest.mark.unit


_RECEIPT_PATH_CASES = [
    ("success", "structured_prompt"),
    ("success", "worker_text"),
    ("success", "ask_resource_worker"),
    ("top_failure", "structured_prompt"),
    ("top_failure", "worker_text"),
    ("top_failure", "ask_resource_worker"),
    ("child_failure", "structured_prompt"),
    ("child_failure", "worker_text"),
    ("child_failure", "ask_resource_worker"),
    ("incomplete", "structured_prompt"),
    ("incomplete", "worker_text"),
    ("incomplete", "ask_resource_worker"),
    ("truncated", "structured_prompt"),
]


@pytest.mark.parametrize(("fault", "path_name"), _RECEIPT_PATH_CASES)  # test-lint: allow-large-table (full matrix of receipt faults across supported paths)
def test_worker_receipt_decision_and_artifacts_agree_between_operator_paths(fault, path_name):
    from corsi.orchestration.worker_capability import WorkerText, ask_resource_worker

    response = complete_receipt("valid-looking text")
    expected = None
    if fault == "top_failure":
        response["error"] = "top-level failure"
        expected = "Resource Worker failed: top-level failure"
    elif fault == "child_failure":
        response["records"][0]["error"] = "subrecord failure"
        expected = "Resource Worker failed: subrecord failure"
    elif fault == "incomplete":
        response["agent_usage"]["complete"] = False
        expected = "Resource Worker usage incomplete"
    elif fault == "truncated":
        response = SimpleNamespace(content="valid-looking text", finish_reason="length")
        expected = "Structured Worker response truncated"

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


def _closed_502():
    generic_rejection = "Invalid request or trusted model budget exhausted"
    native = dict(
        operation="ask",
        execution_completed=False,
        committed=False,
        steps=[
            dict(
                type="process_lifecycle",
                agent_id="corsi_worker",
                lifecycle=dict(process_exited=True, scope_assigned=True, scope_closed=True, cleanup_error=None),
            )
        ],
    )

    return dict(
        error="403 Trusted model policy rejected request",
        output="",
        files={},
        records=[native],
        agent_usage=dict(complete=False, call_count=1, usage=None),
        upstream_gateway=dict(
            stopped=True,
            settlement_complete=True,
            settlement_pending=0,
            max_calls=1,
            violations=[generic_rejection],
            records=[dict(status_code=502, error="Model HTTP 502")],
        ),
    )


@pytest.mark.parametrize("has_upstream_error", [False, True])
def test_worker_error_reports_only_confirmed_gateway_outcomes(has_upstream_error):
    from corsi.adapters.worker.response import checked_response
    from corsi.report.progress import http_failure

    receipt = _closed_502()
    if not has_upstream_error:
        receipt["upstream_gateway"]["records"] = []
    with pytest.raises(InvalidOperatorOutput) as failure:
        checked_response(receipt, operation="ask")
    message = str(failure.value)
    assert "local model gateway HTTP 403" in message
    assert ("upstream model HTTP 502" in message) is has_upstream_error
    displayed = http_failure(message)
    assert "本地模型网关 HTTP 403" in displayed
    assert ("上游模型 HTTP 502" in displayed) is has_upstream_error
