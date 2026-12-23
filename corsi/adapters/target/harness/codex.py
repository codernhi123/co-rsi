# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Project Broker requests onto the Codex SDK runner."""

from functools import partial

from corsi.adapters.shared.task_entry import run_prepared_task
from corsi.harness.codex.runner import execute_sdk_task


def _task_options(options, *, source_build):
    operation = options.get("worker_operation")
    if operation not in (None, "ask", "edit"):
        raise ValueError("Unsupported Codex Worker operation")
    artifact = options.get("source_artifact") if source_build else None
    if source_build and (operation is not None or not isinstance(artifact, dict)):
        raise ValueError("Codex source Task requires a compiled Target artifact")
    return artifact


def _execute_task(options, question, source, working, private, artifact):
    operation = options.get("worker_operation")
    if operation == "ask":
        working.mkdir(exist_ok=True)
    return execute_sdk_task(
        options,
        question,
        source if operation is None else None,
        working,
        artifact,
    )


def run_pinned_task():
    run_prepared_task(
        _execute_task, preflight=partial(_task_options, source_build=False), error_label="CodexTaskSetupError"
    )


def run_source_task():
    run_prepared_task(
        _execute_task, preflight=partial(_task_options, source_build=True), error_label="CodexTaskSetupError"
    )
