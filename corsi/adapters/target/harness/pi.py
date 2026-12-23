# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hand prepared Broker tasks to the pi runner."""

import asyncio
from functools import partial

from corsi.adapters.shared.task_entry import run_prepared_task
from corsi.adapters.target.harness.pinned import runner_failure
from corsi.harness.pi.runner import run_task


def _execute(request, question, source, working, private, checked, source_build=False):
    try:
        operation = request.get("worker_operation")
        if operation not in (None, "ask", "edit"):
            raise ValueError("Unsupported Pi Worker operation")
        if source_build and operation is not None:
            raise ValueError("Pi source Task accepts Target calls only")
        artifact = request["source_artifact"] if source_build else None
        if source_build and artifact is None:
            raise ValueError("Invalid source artifact identity")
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
                artifact=artifact,
            )
        )
    except Exception as error:
        return runner_failure(error)


def run_pinned_task():
    run_prepared_task(_execute, error_label="PiTaskSetupError", private_workspace=True)


def run_source_task():
    run_prepared_task(partial(_execute, source_build=True), error_label="PiTaskSetupError", private_workspace=True)
