# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional batch orchestration built on the existing per-candidate stage executor."""

from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import ExecutionFailed, decode, encode
from corsi.kernel.scheduling import ExecutionRequest
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.snapshot_store import ScopeViolation

FAILURES = (ExecutionFailed, InvalidOperatorOutput, InvalidEvaluationResult, ScopeViolation)


def policy_steps(kernel, key, spec, method, args, validate):
    saved = kernel.journal.get(key)
    if saved is not None:
        validate(saved)
        return saved
    stop = kernel.stop_reason()
    if stop:
        raise BudgetExhausted(stop)
    arguments = kernel.journal.get(f"{key}:input")
    if arguments is None:
        arguments = kernel.journal.put(f"{key}:input", dict(args=encode(args)))
    execution_id = f"{kernel.archive.run_id}:{key}"
    result = kernel.journal.get(f"{key}:execution")
    if result is None:
        result = kernel.executor.recover(execution_id)
        if result is None:
            result = yield ExecutionRequest(
                (execution_id, spec, method, decode(arguments["args"])),
                dict(timeout=kernel.config["stage_timeout"], deadline=kernel.deadline, cancelled=kernel.cancelled),
            )
        result = kernel.journal.put(f"{key}:execution", result)
    if result["status"] != "completed":
        raise ExecutionFailed(result)
    value = decode(result["value"])
    validate(value)
    return kernel.journal.put(key, value)
