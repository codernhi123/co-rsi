# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic managed unranked showcase execution separate from scored evaluations."""

from __future__ import annotations

import hashlib
import json
import secrets

from corsi.contracts.benchmark import AdapterError, Task
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.substrate.metering.llm_meter import BudgetExhausted, CallContext


def managed_showcase(runtime, snapshot, key, players):
    """Schedule an unranked spectator match through the managed Target."""
    task = next(task for task in runtime.tasks if task.split == "train")
    saved = runtime.load_record(key + ":showcase-seed")
    if saved is None:
        excluded = {task.public_input.get("seed") for task in runtime.tasks}
        seed = secrets.randbelow(2**31 - 1) + 1
        while seed in excluded:
            seed = secrets.randbelow(2**31 - 1) + 1
        saved = runtime.record(key + ":showcase-seed", dict(seed=seed))
    seed = saved["seed"]
    group = dict(seed=0, order=players, round=key)
    content = hashlib.sha256(json.dumps([task.content_id, group, seed], sort_keys=True).encode()).hexdigest()
    witness = Task(
        task.task_id + "@showcase",
        content,
        "train",
        dict(task.public_input, seed=seed, optimization_group=group, evaluation_purpose="showcase"),
        seed=seed,
    )
    runtime.execute_showcase(key + ":showcase", snapshot, witness)


def execute_managed(kernel, key, snapshot, task):
    from corsi.kernel.dispatch.worker import decode
    from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
    from corsi.kernel.evaluation.evaluator import (
        _billing_receipt,
        _execution_result,
        _validate_execution_artifacts,
    )
    from corsi.kernel.evaluation.managed import ManagedEvaluation

    committed = kernel.journal.get(key + ":result")
    if committed is not None:
        if committed["snapshot_id"] != snapshot or committed["content_id"] != task.content_id:
            raise ValueError("Showcase conflicts with the committed result")
        return
    # Archives from the earlier managed showcase kept their receipt as an evaluation.
    old = kernel.archive.evaluation(key)
    if old is not None:
        event = old["event"]
        if event.get("metadata", {}).get("invocation") != "manual" and event["conditions"]["task_ids"] == [
            task.task_id
        ]:
            report = EvaluationRecorder(kernel.archive).load(key)[-1]["report"]
            if report["snapshot_id"] != snapshot or not report["complete"]:
                raise InvalidEvaluationResult("Archived showcase did not finish completely")
            if report["conditions"]["tasks"] != [[task.task_id, task.content_id]] or any(
                item["status"] != "graded" for item in report["items"]
            ):
                raise InvalidEvaluationResult("Archived showcase did not finish completely")
            return

    calls = ManagedEvaluation(kernel.executor, kernel.target, kernel.benchmark, kernel.cancelled)
    options = decode(kernel.config["evaluation_options"])
    timeout = options.get("execution_timeout") or calls.target.execution_timeout
    if options.get("total_timeout") is not None:
        timeout = min(timeout, options["total_timeout"])
    execution_id = "spectator:" + hashlib.sha256(key.encode()).hexdigest()
    if kernel.executor.recover(execution_id) is None:
        stop = kernel.stop_reason()
    else:
        stop = None
    if stop:
        raise BudgetExhausted(stop)
    result, error = {}, None
    try:
        result = calls.run("execute", task, None, snapshot, timeout, execution_id, deadline=kernel.deadline)
        evidence = _execution_result(result, task, snapshot, calls.target)
        _validate_execution_artifacts(kernel.archive.directory, evidence["artifacts"])
    except (OSError, ValueError) as exc:
        error = exc
    except AdapterError as exc:
        result = exc.facts
        error = exc
    usage, _ = _billing_receipt(result.get("token_usage"))
    kernel.meter.record(
        execution_id,
        CallContext(
            kernel.archive.run_id,
            "target_usage",
            "execute",
            evaluation_id=key,
            snapshot_id=snapshot,
            task_id=task.task_id,
        ),
        usage.get("usage"),
        provider=usage.get("provider", getattr(calls.target, "usage_provider", "")),
        model=usage.get("model", getattr(calls.target, "usage_model", "")),
        granularity=usage.get("granularity", "aggregate"),
        call_count=usage.get("call_count"),
        scope_id=usage.get("scope_id"),
        normalization=usage.get("normalization"),
        complete=usage.get("complete", True),
        metering=getattr(calls.target, "metering", "none"),
    )
    if error is not None or result.get("status") != "completed":
        raise InvalidEvaluationResult("Selected lineup showcase did not finish completely") from error
    output = result["output"]
    rollout = output.get("rollout") if isinstance(output, dict) else None
    kernel.journal.put(
        key + ":result",
        dict(snapshot_id=snapshot, content_id=task.content_id, execution_id=execution_id, rollout=rollout),
    )
