# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read recorded evaluation evidence without algorithm-specific policy."""

from statistics import mean

from corsi.kernel.evaluation.evaluation_records import (
    EvaluationRecorder,
    manual_evaluation_key,
    verified_managed_report,
)


def task_scores(report, metric):
    groups = {}
    for item in report["items"]:
        groups.setdefault(item["task_id"], []).append(item["scores"][metric])
    return {task: mean(scores) for task, scores in groups.items()}


def validation_report(kernel, snapshot_id, *, conditions=None):
    from corsi.contracts.validation import InvalidEvaluationResult, validate_formal_evaluation

    if conditions is None:
        conditions = kernel.formal_evaluation_conditions("val")
    records = kernel.archive.query(purpose="val", snapshot=kernel.snapshot_reference(snapshot_id))
    for row in reversed(records):
        event = row["event"]
        metadata = event.get("metadata", {})
        if (
            not metadata.get("complete")
            or metadata.get("invocation") == "manual"
            or kernel.archive.get(f"runtime:{manual_evaluation_key(event['evaluation_id'])}") is not None
        ):
            continue
        try:
            if metadata.get("imported_from"):
                report = EvaluationRecorder(kernel.archive).load(event["evaluation_id"])[-1]["report"]
            else:
                report = verified_managed_report(kernel.archive, event)
            return validate_formal_evaluation(report, snapshot_id=snapshot_id, split="val", conditions=conditions)
        except InvalidEvaluationResult:
            continue
    raise InvalidEvaluationResult("Eligible version lacks a formal primary metric from a comparable Validation report")


def metric_calls(kernel, *, through=None):
    total = 0
    for row in kernel.archive.query(kind="evaluation_recorded"):
        if through is not None and row["sequence"] > through:
            continue
        event = row["event"]
        if (
            event["purpose"] not in ("train", "val")
            or event.get("metadata", {}).get("invocation") == "manual"
            or event.get("metadata", {}).get("imported_from")
        ):
            continue
        report = EvaluationRecorder(kernel.archive).load(event["evaluation_id"])[-1]["report"]
        total += report["planned"]
    return total
