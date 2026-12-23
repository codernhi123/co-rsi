# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Submit an operator's structured prompt under its business artifact names."""

import json

from corsi.orchestration.worker_capability import invoke_worker


def invoke_with_receipt(ctx, name, template, data, *, system_prompt_suffix="", effective_input_artifact=None):
    messages = [
        dict(role="system", content=template),
        dict(role="user", content=json.dumps(data, ensure_ascii=False)),
    ]
    if ctx.record is None:
        raise ValueError("Managed model and artifact capabilities are required")
    ctx.record(f"{name}-input", dict(messages=messages))
    return invoke_worker(
        ctx,
        f"{name}-response",
        messages=messages,
        error_artifact=f"{name}-error",
        system_prompt_suffix=system_prompt_suffix,
        effective_input_artifact=effective_input_artifact,
    )


def invoke(ctx, name, template, data):
    output, _ = invoke_with_receipt(ctx, name, template, data)
    return output
