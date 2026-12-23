# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Grade a snapshot aggregator using predictions already present in evaluation reports."""

import time
from collections.abc import Iterable
from copy import deepcopy

from corsi.contracts.benchmark import AdapterError
from corsi.contracts.evaluation import EvalReport, validate_report
from corsi.substrate.sandbox.sandbox_hook import run_sandbox_hook

from .evaluator import Evaluator, _finite, _json


def extract_first_order_predictions(
    member_reports: Iterable[EvalReport], task_ids: Iterable[str] | None = None,
) -> dict[tuple[str, int], list[dict]]:
    """Index successful archived outputs by (task ID, repetition), in member order.

    Each prediction carries its snapshot ID, evaluation ID and output. Executions
    without an archived output are omitted, including failed attempts.
    """
    selected = None if task_ids is None else set(task_ids)
    predictions = {}
    for report in member_reports:
        for item in report["items"]:
            if selected is not None and item["task_id"] not in selected:
                continue
            for call in reversed(item["calls"]):
                if call["stage"] != "execute" or call.get("error") is not None:
                    continue
                result = call.get("result")
                if not isinstance(result, dict) or result.get("status") != "completed":
                    continue
                if "answer" in result:
                    output = result["answer"]
                elif "output" in result:
                    output = result["output"]
                else:
                    continue
                key = (item["task_id"], item["repetition"])
                predictions.setdefault(key, []).append(dict(
                    snapshot_id=report["snapshot_id"],
                    evaluation_id=report["evaluation_id"],
                    output=deepcopy(output),
                ))
                break
    return predictions


class _EnsembleCalls:
    def __init__(self, benchmark, files, predictions, runner, entrypoint, function_name, timeout, run_id, text):
        self.benchmark = benchmark
        self.files, self.predictions, self.runner = files, predictions, runner
        self.entrypoint, self.function_name = entrypoint, function_name
        self.timeout, self.run_id, self.text = timeout, run_id, text

    def run(self, stage, task, scoring_input, snapshot_id, timeout, execution_id, *, deadline):
        if stage == "grade":
            return self.benchmark.grade(task, scoring_input, timeout=timeout)
        payload = dict(
            task_id=task.task_id,
            repetition=task.repetition,
            public_input=task.public_input,
            member_predictions=deepcopy(self.predictions.get((task.task_id, task.repetition), [])),
        )
        started = time.monotonic()
        try:
            output = _json(self.runner(
                self.files,
                self.entrypoint,
                payload,
                function_name=self.function_name,
                timeout=min(self.timeout, timeout),
                run_id=self.run_id,
                execution_id=execution_id,
            ))
        except Exception as exc:
            raise AdapterError(f"Ensemble hook failed: {exc}") from exc
        result = dict(status="completed", output=output, elapsed=time.monotonic() - started, artifacts=[])
        if self.text:
            if not isinstance(output, str):
                raise ValueError("Text ensemble hooks must return a JSON string")
            result.update(answer=output, output=None)
        return result


def evaluate_ensemble(
    *, run_id, evaluation_id, aggregator_snapshot_id, aggregator_files, member_reports, tasks,
    benchmark, prepared, save, split, attempt_id=None, task_ids=None,
    entrypoint="ensemble.py", function_name="ensemble",
    primary_metric=None, timeout=10.0, hook_runner=None, wall_clock=time.time,
) -> EvalReport:
    """Grade an aggregator per task and archived repetition without executing members.

    The first member provides the comparison plan's seed, repetitions and execution
    budget. The hook receives only public task input and archived execution outputs.
    Save accepts the same evaluation facts as Evaluator.
    """
    reports = tuple(member_reports)
    if not reports:
        raise ValueError("Ensemble evaluation requires at least one member report")
    if not _finite(timeout) or timeout <= 0:
        raise ValueError("Hook timeout must be finite and positive")
    if not isinstance(aggregator_snapshot_id, str) or not aggregator_snapshot_id.strip():
        raise ValueError("Invalid aggregator snapshot identity")
    reference = reports[0]["conditions"]
    tasks = tuple(tasks)
    selected = {task.task_id: task.content_id for task in tasks if task.split == split}
    if task_ids is not None:
        allowed_ids = set(task_ids)
        selected = {task_id: content_id for task_id, content_id in selected.items() if task_id in allowed_ids}
    for report in reports:
        validate_report(report)
        conditions = report["conditions"]
        if report["split"] != split or any(conditions[key] != reference[key] for key in ("repetitions", "seed")):
            raise ValueError("Ensemble member split, repetitions and seed must match")
        if any(
            task_id in selected and selected.get(task_id) != content_id
            for task_id, content_id in conditions["tasks"]
        ):
            raise ValueError("Ensemble member task content does not match")
    members = [
        dict(snapshot_id=report["snapshot_id"], evaluation_id=report["evaluation_id"]) for report in reports
    ]
    predictions = extract_first_order_predictions(reports, selected)
    spec = prepared["conditions"].get("execution", {}).get("result", {})
    runner = _EnsembleCalls(
        benchmark, aggregator_files, predictions, run_sandbox_hook if hook_runner is None else hook_runner,
        entrypoint, function_name, timeout, run_id, spec.get("kind") == "text",
    )

    def record(fact):
        if fact["kind"] == "report":
            fact["report"].update(aggregator_snapshot_id=aggregator_snapshot_id, ensemble_members=deepcopy(members))
            validate_report(fact["report"])
        save(fact)

    record.archive = getattr(save, "archive", None)
    evaluator = Evaluator(
        tasks, None, benchmark, record, prepared=prepared, primary_metric=primary_metric,
        call_runner=runner, wall_clock=wall_clock,
    )
    report = evaluator.evaluate(
        run_id=run_id,
        evaluation_id=evaluation_id,
        snapshot_id=aggregator_snapshot_id,
        split=split,
        attempt_id=attempt_id,
        task_ids=task_ids,
        repetitions=reference["repetitions"],
        seed=reference["seed"],
        execution_timeout=reference["execution_timeout"],
        grading_timeout=reference["grading_timeout"],
        include_execution_inputs="execution_inputs" in reference,
    )
    report.update(aggregator_snapshot_id=aggregator_snapshot_id, ensemble_members=members)
    validate_report(report)
    return report
