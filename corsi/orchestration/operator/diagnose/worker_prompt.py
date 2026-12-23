# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind structured diagnosis requirements to one public Train request."""

import json
from dataclasses import fields
from uuid import uuid4

from corsi.orchestration.operator.diagnose.prompt_templates import (
    DIAGNOSIS_GUIDANCE,
    FINAL_DIAGNOSIS_CONTRACT_FORMAT,
)
from corsi.orchestration.operator.shared.structured_prompt import invoke_with_receipt
from corsi.orchestration.worker_capability import WorkerText


def _contract_suffix(data, finding_type, example_fields, guidance):
    if not isinstance(data, dict):
        raise ValueError("Structured diagnosis requires a JSON object")
    files, components, rollout = (data.get(key) for key in ("files", "components", "rollout"))
    if not all(isinstance(value, dict) for value in (files, components, rollout)):
        raise ValueError("Structured diagnosis requires visible files, components and a public Train rollout")
    # Some Train projections keep task IDs and evidence without a split label.
    if rollout.get("split", "train") != "train":
        raise ValueError("Structured diagnosis requires a public Train rollout")
    items = rollout.get("items")
    if not isinstance(items, (list, tuple)) or not all(
        isinstance(item, dict) and isinstance(item.get("task_id"), str) for item in items
    ):
        raise ValueError("Structured diagnosis requires a task ID for each public Train item")
    references = dict(
        paths=sorted(files), components=sorted(components), task_ids=sorted({i["task_id"] for i in items})
    )
    examples = dict(
        observation="nonempty observation",
        hypothesis="nonempty hypothesis",
        **{key: [] for key in references},
        insufficient_evidence="",
    )
    examples.update(example_fields or {})
    names = [field.name for field in fields(finding_type)]
    if any(name not in examples for name in names):
        raise ValueError("Each finding field requires a diagnosis example")
    example = dict(summary="nonempty summary", findings=[{name: examples.get(name) for name in names}])
    return FINAL_DIAGNOSIS_CONTRACT_FORMAT.format(
        example=json.dumps(example, ensure_ascii=False, separators=(",", ":")),
        guidance=guidance,
        references=json.dumps(references, ensure_ascii=False),
    )


def invoke(
    ctx, name, template, data, *, finding_type, example_fields=None, guidance=DIAGNOSIS_GUIDANCE,
    effective_input_artifact=None,
):
    output, receipt = invoke_with_receipt(
        ctx,
        name,
        template,
        data,
        system_prompt_suffix=_contract_suffix(data, finding_type, example_fields, guidance),
        effective_input_artifact=effective_input_artifact or "diagnosis-effective-input-" + uuid4().hex,
    )
    if isinstance(ctx.model, WorkerText) or (isinstance(receipt, dict) and "agent_usage" in receipt):
        stripped = output.strip()
        if stripped.startswith(("```json\n", "```\n")) and stripped.endswith("\n```"):
            # The diagnosis validator owns JSON errors and the correction policy.
            output = stripped.partition("\n")[2].removesuffix("\n```")
            ctx.record("diagnosis-envelope", dict(kind="complete_json_fence"))
    return output
