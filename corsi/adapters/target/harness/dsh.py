# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Hand prepared Broker tasks to the dsh runner."""

from functools import partial
from time import time

from corsi.adapters.shared.task_entry import run_prepared_task
from corsi.adapters.target.harness.pinned import runner_failure
from corsi.harness.dsh.runner import run_task


def execute(request, question, source, working, private, checked, *, source_build=False, settle=None):
    """Run a prepared DSH task with an optional post-turn callback."""
    try:
        operation = request.get("worker_operation")
        if operation not in (None, "ask", "edit"):
            raise ValueError("Unsupported DSH Worker operation")
        artifact = request["source_artifact"] if source_build else None
        if source_build and artifact is None:
            raise ValueError("Invalid source artifact identity")
        options = {} if settle is None else {"settle": settle}
        return run_task(
            question,
            source if operation is None else None,
            working,
            private,
            llm=request["config"],
            expected=request["runtime_identity"],
            timeout=request["timeout"],
            tools_enabled=operation != "ask",
            artifact=artifact,
            **options,
        )
    except Exception as error:
        return runner_failure(error)


def run_in_workspace(options, question, source, working, private):
    """Run DSH in a prepared checkout and record closure of its native session."""
    if "worker_operation" in options or "source_artifact" in options:
        raise ValueError("DSH workspace execution requires a fixed Target")
    timeout = min(options["timeout"], options["deadline"] - time())
    if timeout <= 0:
        raise TimeoutError("DSH Task deadline exceeded")
    ready_for_result = False

    def mark_settled():
        nonlocal ready_for_result
        ready_for_result = True

    result = execute(
        dict(options, timeout=timeout),
        question,
        source,
        working,
        private,
        None,
        settle=mark_settled,
    )
    return dict(result, ready_for_result=ready_for_result)


def workspace_patch_stop(steps, audit, max_calls):
    """Recognize a settled DSH turn capped by the trusted gateway."""
    records = audit["records"]
    if not records or not all(record.get("usage") for record in records):
        return None
    native = next((step.get("finish_reason") for step in steps if step.get("type") == "dsh_workspace_settled"), None)
    physical_limit = audit["violations"] == ["Trusted Messages call limit reached"] or (
        not audit["violations"] and audit.get("budget_exhausted") is True and bool(audit.get("task_budget_rejections"))
    )
    if native == "error" and physical_limit:
        if len(records) == max_calls and all(not record.get("error") for record in records):
            return "physical_call_limit"
    if native != "max-tokens" or audit["violations"]:
        return None
    last = records[-1]
    if (
        all(not record.get("error") for record in records[:-1])
        and last.get("finish_reason") == "max_tokens"
        and last.get("error") == "Messages generation stopped: max_tokens"
    ):
        return "output_limit"
    return None


def run_pinned_task():
    run_prepared_task(execute, error_label="DshTaskSetupError", private_workspace=True)


def run_source_task():
    run_prepared_task(partial(execute, source_build=True), error_label="DshTaskSetupError", private_workspace=True)
