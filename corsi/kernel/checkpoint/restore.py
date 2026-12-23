# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read an imported round and check that its evaluations still match the consumer."""

from corsi.kernel.checkpoint.algorithm import encode_state
from corsi.kernel.checkpoint.binding import checkpoint_for
from corsi.kernel.checkpoint.compatibility import accepts
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder


def imported(kernel, method):
    saved = kernel.journal.get("branch:state")
    if saved is None:
        return 0, None
    if not accepts(method, saved["method"], saved["schema_version"]):
        raise ValueError(f"Checkpoint state is incompatible with {method}")
    payload = saved["state"]
    if isinstance(payload, dict) and any(key in payload for key in ("$map", "$type", "$wire_buffers")):
        payload = encode_state(decode(payload))
    state = checkpoint_for(method).load(payload, saved.get("state_version", 1))
    return saved["completed_round"], state


def _condition_options(evaluation):
    return {
        key: evaluation[key]
        for key in ("repetitions", "seed", "execution_timeout", "grading_timeout")
        if key in evaluation
    }


def report_conditions(evaluator, report, evaluation):
    """Rebuild a report's task subset under the current evaluation consumer."""
    split = report["split"]
    observed = report["conditions"]
    task_ids = tuple(task_id for task_id, _ in observed["tasks"]) if split == "train" else None
    try:
        expected = evaluator.conditions(split, task_ids=task_ids, **_condition_options(evaluation))
    except ValueError:
        return False
    return expected == observed


def validate_imported_reports(archive, tasks, target, benchmark, evaluation, prepared):
    from corsi.kernel.evaluation.evaluator import Evaluator

    evaluator = Evaluator(
        tasks, target, benchmark, None, prepared=prepared, primary_metric=evaluation.get("primary_metric")
    )
    for row in archive.query(kind="evaluation_recorded"):
        event = row["event"]
        if event.get("metadata", {}).get("imported_from"):
            report = EvaluationRecorder(archive).load(event["evaluation_id"])[-1]["report"]
            if not report_conditions(evaluator, report, evaluation):
                raise ValueError(
                    f"Imported evaluation conditions changed: {event['evaluation_id']}. "
                    "Create a new branch to plan evaluation under the current environment."
                )


def report_for(archive, evaluator, evaluation, key, snapshot_id, split, task_ids):
    if archive.get("runtime:branch:state"):
        event = archive.evaluation(key)
        if event and event["event"].get("metadata", {}).get("imported_from"):
            report = EvaluationRecorder(archive).load(key)[-1]["report"]
            expected = evaluator.conditions(
                split,
                task_ids=task_ids,
                **_condition_options(evaluation),
            )
            if (report["snapshot_id"], report["split"], report["conditions"]) != (
                snapshot_id,
                split,
                expected,
            ):
                raise ValueError(f"Imported evaluation does not match the requested plan: {key}")
            return report
    return None
