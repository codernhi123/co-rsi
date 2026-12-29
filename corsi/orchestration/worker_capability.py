# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deliver usable Worker text while retaining the original receipt."""

import asyncio
import os
import time
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

from corsi.adapters.worker.response import checked_response
from corsi.contracts.validation import InvalidOperatorOutput


def _artifact_value(receipt, *, omit_files):
    if isinstance(receipt, dict):
        return {key: value for key, value in receipt.items() if key != "files"} if omit_files else receipt
    if hasattr(receipt, "model_dump"):
        return receipt.model_dump(mode="json")
    return {
        "content": receipt if isinstance(receipt, str) else getattr(receipt, "content", None),
        "finish_reason": getattr(receipt, "finish_reason", None),
    }


async def call_worker(
    ctx,
    artifact,
    *,
    require_native=False,
    omit_files=False,
    error_artifact=None,
    require_record=True,
    system_prompt_suffix="",
    effective_input_artifact=None,
    **request,
):
    """Archive the reply before validation. Candidate bytes use the workspace channel."""
    record = ctx.record
    model = getattr(ctx, "llm", None)
    if model is None or (require_record and record is None):
        raise ValueError("Managed model and artifact capabilities are required")
    if system_prompt_suffix:
        if isinstance(model, WorkerText):
            # Apply the caller's suffix only after native wrappers finish.
            request = dict(
                request,
                system_prompt_suffix=system_prompt_suffix,
                effective_input_artifact=effective_input_artifact,
            )
        else:
            messages = deepcopy(request.get("messages"))
            system = messages[0] if isinstance(messages, (list, tuple)) and messages else None
            if (
                not isinstance(system, dict)
                or system.get("role") != "system"
                or not isinstance(system.get("content"), str)
            ):
                raise ValueError("A Worker prompt suffix requires an initial system message")
            system["content"] += system_prompt_suffix
            if record is not None and effective_input_artifact:
                record(effective_input_artifact, dict(messages=messages))
            request = dict(request, messages=messages)
    try:
        receipt = await model.invoke(**request)
    except Exception as exc:
        result = getattr(exc, "result", None)
        if result is None:
            result = getattr(exc, "agent_result", None)
        if record is not None:
            if result is not None:
                record(artifact, _artifact_value(result, omit_files=omit_files))
            record(
                error_artifact or artifact + "-error",
                {"kind": type(exc).__name__, "reason": str(exc)},
            )
        raise

    if record is not None:
        record(artifact, _artifact_value(receipt, omit_files=omit_files))
    try:
        if (
            require_native
            or isinstance(receipt, dict)
            and receipt.keys() & {"output", "records", "agent_usage", "error"}
        ):
            return checked_response(receipt, operation=request.get("operation"))["output"], receipt
        if isinstance(receipt, dict):
            content, finish = receipt.get("content"), receipt.get("finish_reason")
        else:
            content = receipt if isinstance(receipt, str) else getattr(receipt, "content", None)
            finish = getattr(receipt, "finish_reason", None)
        if finish == "length":
            raise InvalidOperatorOutput("Structured Worker response truncated (output token limit exhausted)")
        if not isinstance(content, str):
            raise InvalidOperatorOutput("Structured Worker response requires text")
        return content, receipt
    except InvalidOperatorOutput as exc:
        if record is not None:
            record(
                error_artifact or artifact + "-error",
                {"kind": type(exc).__name__, "reason": str(exc)},
            )
        raise


def invoke_worker(ctx, artifact, **options):
    """Synchronous entry point for operators running in supervised processes."""
    return asyncio.run(call_worker(ctx, artifact, **options))


def within_worker_deadline():
    """Check whether the supervised operator has time for another Worker call."""
    try:
        return time.time() < float(os.environ.get("CORSI_EXECUTION_DEADLINE", "inf"))
    except ValueError:
        return False


def ask_resource_worker(ctx, instruction):
    """Issue the resource editing text request and return its validated receipt."""
    _, receipt = invoke_worker(
        ctx,
        "resource-call-" + uuid4().hex,
        operation="ask",
        instruction=instruction,
        require_native=True,
    )
    return receipt


class WorkerText:
    def __init__(self, ctx):
        self.ctx = ctx

    async def invoke(self, *, messages, system_prompt_suffix="", effective_input_artifact=None):
        content, _ = await call_worker(
            self.ctx,
            "resource-call-" + uuid4().hex,
            messages=messages,
            require_native=True,
            system_prompt_suffix=system_prompt_suffix,
            effective_input_artifact=effective_input_artifact,
        )
        return SimpleNamespace(content=content)
