# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hand prepared Broker tasks to the claude runner."""

import asyncio

from corsi.adapters.shared.task_entry import run_prepared_task
from corsi.adapters.target.harness.pinned import runner_failure
from corsi.harness.claude.runner import run_task


def _execute(request, question, source, working, private, checked):
    try:
        operation = request.get("worker_operation")
        if operation not in (None, "ask", "edit"):
            raise ValueError("Unsupported Claude Worker operation")
        return asyncio.run(
            run_task(
                question,
                source if operation is None else None,
                working,
                private,
                llm=request["config"],
                expected=request["runtime_identity"],
                timeout=request["timeout"],
                tools_enabled=operation != "ask",
            )
        )
    except Exception as error:
        return runner_failure(error)


def run_pinned_task():
    run_prepared_task(_execute, error_label="ClaudeTaskSetupError", private_workspace=True)
