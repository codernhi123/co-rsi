# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evaluation scheduling. Adapters own bounded calls and isolated workspaces.

The save callback durably stores each fact before scheduling can advance. Storage
errors propagate; callers retry persistence, never restart a completed target.
"""

import contextlib
import copy
import hashlib
import json
import math
import random
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Protocol

from corsi.contracts.benchmark import (
    DEFAULT_GRADING_TIMEOUT,
    AdapterError,
    Benchmark,
    PreparedBenchmark,
    Task,
    aggregate_scores,
    execution_spec,
    validate_execution_input,
    validate_metrics,
)
from corsi.contracts.evaluation import (
    TASK_EXECUTION_FAILURE_KINDS,
    EvalReport,
    evaluation_complete,
    scored_task_execution_failure,
    validate_report,
)
from corsi.contracts.evaluation import ExecutionUncertain as ExecutionUncertain
from corsi.contracts.evaluation import Recovery as Recovery
from corsi.contracts.evaluation import validate_comparable as validate_comparable
from corsi.kernel.evaluation.outcomes import verdict_summary_from_items
from corsi.substrate.execution.retry_policy import CancelToken, RetryPolicy
from corsi.substrate.metering.llm_meter import BudgetExhausted, CallContext
from corsi.substrate.preparation import execution_artifact_references
from corsi.substrate.sandbox.audit import valid_role_usage
from corsi.substrate.storage._archive_storage import artifact_digest
from corsi.substrate.telemetry.runtime_logging import emit


class TargetAdapter(Protocol):
    execution_timeout: float

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir) -> dict:
        """Validate and normalize configuration for a Target binding."""
        ...

    @classmethod
    def from_runtime(cls, config: dict, runtime: dict) -> "TargetAdapter":
        """Construct a Target for the bound run and execution conditions."""
        ...

    def execute(self, snapshot_id: str, task: Task, *, timeout: float) -> dict:
        """Return JSON output/facts; terminate before return, even on timeout.

        Each call starts in a clean environment without private grading files.
        Persist referenced output files before destroying the workspace. Raise
        retryable only after confirming old execution ended and repetition is safe.
        """
        ...


@dataclass(frozen=True)
class _ItemTimeouts:
    deadline: float
    execution: float
    grading: float


def _finite(value):
    return (isinstance(value, (float, int)) and not isinstance(value, bool)) and math.isfinite(value)


def _json(value):
    return json.loads(json.dumps(value, allow_nan=False, sort_keys=True))


def _identity(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _artifact_references(value):
    return isinstance(value, list) and all(
        isinstance(ref, dict)
        and ref.keys() == {"path", "sha256"}
        and isinstance(ref["path"], str)
        and bool(ref["path"])
        and isinstance(ref["sha256"], str)
        and len(ref["sha256"]) == 64
        and all(char in "0123456789abcdef" for char in ref["sha256"])
        for ref in value
    )


_TOKEN_COUNTERS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")


def _billing_receipt(value):
    if value is None:
        return {}, True
    if not isinstance(value, dict):
        return {"complete": False}, False
    if "components" in value:
        parts = value["components"]
        if set(value) - {"components", "usage", "complete"} or not isinstance(parts, list):
            return ({"complete": False}, False)
        if not parts or len(parts) > 32:
            return ({"complete": False}, False)
        normalized_parts = []
        ids = set()
        all_valid = True
        for part in parts:
            if (
                not isinstance(part, dict)
                or set(part) - {"id", "receipt", "metering"}
                or not {"id", "receipt"} <= set(part)
            ):
                return {"complete": False}, False
            if "metering" in part and part["metering"] not in ("gateway", "external", "none"):
                return ({"complete": False}, False)
            if not isinstance(part["id"], str) or not part["id"]:
                return ({"complete": False}, False)
            if part["id"] in ids or not isinstance(part["receipt"], dict):
                return ({"complete": False}, False)
            if "components" in part["receipt"]:
                return ({"complete": False}, False)
            ids.add(part["id"])
            receipt, valid = _billing_receipt(part["receipt"])
            all_valid &= valid
            normalized_parts.append(
                dict(id=part["id"], receipt=receipt, **({"metering": part["metering"]} if "metering" in part else {}))
            )
        usages = [part["receipt"].get("usage") or {} for part in normalized_parts]
        counters = {}
        for key in _TOKEN_COUNTERS:
            counts = [usage.get(key) for usage in usages if usage.get(key) is not None]
            if counts:
                counters[key] = sum(counts)
        complete = all(part["receipt"].get("complete", True) is True for part in normalized_parts)
        if "usage" in value:
            summary = value["usage"]
            if summary != counters or any(type(count) is not int for count in summary.values()):
                all_valid = False
        if "complete" in value and value["complete"] is not complete:
            all_valid = False
        if not all_valid:
            for part in normalized_parts:
                part["receipt"]["complete"] = False
        return dict(components=normalized_parts, usage=counters, complete=complete and all_valid), all_valid
    normalized = {}
    normalization_fields = {
        "input_includes_cache",
        "output_includes_reasoning",
        "absent_cache_is_zero",
    }
    validators = {
        "provider": lambda field: isinstance(field, str),
        "model": lambda field: isinstance(field, str),
        "scope_id": lambda field: field is None or isinstance(field, str),
        "complete": lambda field: field is True or field is False,
        "granularity": lambda field: field in ("aggregate", "detail"),
        "call_count": lambda field: (
            field is None or ((isinstance(field, int) and not isinstance(field, bool)) and field >= 0)
        ),
        "usage": lambda field: field is None or isinstance(field, dict),
        "role_usage": valid_role_usage,
        "normalization": lambda field: (
            field is None
            or (
                isinstance(field, dict)
                and set(field) <= normalization_fields
                and all(option is True or option is False for option in field.values())
            )
        ),
    }
    valid = True
    for key, validate in validators.items():
        if key not in value:
            continue
        if validate(value[key]):
            normalized[key] = value[key]
        else:
            valid = False
    usage = normalized.get("usage")
    if isinstance(usage, dict):
        counters = usage.copy()
        for key in _TOKEN_COUNTERS:
            count = counters.get(key)
            if count is not None and (not (isinstance(count, int) and not isinstance(count, bool)) or count < 0):
                counters.pop(key)
                valid = False
        normalized["usage"] = counters
    if not valid:
        normalized["complete"] = False
    return normalized, valid


def _stage_receipt(value, stage, mode, component_modes):
    """Resolve billing from the prepared policy, including rejected calls and replay."""
    normalized, valid = _billing_receipt(value)
    parts = normalized.get("components")
    if not parts:
        return normalized, valid
    if stage == "execute":
        return {"usage": normalized["usage"], "complete": False}, False
    for part in parts:
        namespace = part["id"].partition(":")[0]
        expected = component_modes.get(namespace, mode)
        if component_modes and namespace not in component_modes:
            valid = False
        if part.get("metering", expected) != expected:
            valid = False
        part["metering"] = expected
    if not valid:
        normalized["complete"] = False
        for part in parts:
            part["receipt"]["complete"] = False
    return normalized, valid


def _execution_result(result, task, snapshot_id, target, *, spec=None):
    if not isinstance(result, dict) or "output" not in result or result.get("status") not in ("completed", "failed"):
        raise ValueError("Target requires output, execution status, finite elapsed and artifact references")
    if (
        not _finite(result.get("elapsed"))
        or result["elapsed"] < 0
        or not _artifact_references(result.get("artifacts", []))
    ):
        raise ValueError("Target requires output, execution status, finite elapsed and artifact references")
    usage = result.get("usage", {})
    if not isinstance(usage, dict) or any(not _finite(v) or v < 0 for v in usage.values()):
        raise ValueError("Target requires finite nonnegative usage")
    payload = result["output"]
    identity = dict(
        snapshot_id=snapshot_id, task_id=task.task_id, content_id=task.content_id, repetition=task.repetition
    )
    for candidate in (result, payload):
        if isinstance(candidate, dict) and any(
            candidate[key].__class__ is not value.__class__ or candidate[key] != value
            for key, value in identity.items()
            if key in candidate
        ):
            raise AdapterError(
                "Target output identity does not match its execution",
                fatal=True,
                facts=result,
            )
    usage = result.get("token_usage")
    if isinstance(usage, dict) and "components" in usage:
        raise AdapterError("Component receipts are restricted to grading", fatal=True, facts=result)
    if getattr(target, "requires_usage", False):
        usage_fact, _ = _billing_receipt(result.get("token_usage"))
        complete = usage_fact.get("complete") is True
        recovered = getattr(target, "allows_incomplete_usage", None)
        if not complete and not (
            recovered is not None
            and result["status"] == "completed"
            and isinstance(payload, dict)
            and recovered(payload)
        ):
            raise AdapterError("Required external Agent usage is incomplete", fatal=True, facts=result)
    scoring = dict(
        identity,
        status=result["status"],
        elapsed=result["elapsed"],
        payload=payload,
        artifacts=result.get("artifacts", []),
    )
    manifest = result.get("execution_artifacts")
    if _incomplete_execution_manifest(manifest):
        raise AdapterError("Required execution evidence is incomplete", fatal=True, facts=result)
    if "result_artifacts" in result:
        scoring["result_artifacts"] = execution_artifact_references(result)
    if "score_receipt" in result:
        from corsi.contracts.external_score import validate_score_receipt

        scoring["score_receipt"] = validate_score_receipt(
            result["score_receipt"],
            identity,
            scoring["artifacts"],
        )
    if "answer" in result:
        if not isinstance(result["answer"], str):
            raise AdapterError("Target answer must be text", fatal=True, facts=result)
        scoring.update(answer=result["answer"], payload=None)
    if spec is not None and result["status"] == "completed":
        named = scoring.get("result_artifacts", {})
        if spec["result"]["kind"] == "git_patch":
            if "git_patch" not in named or "answer" in scoring:
                raise ValueError("Target requires a named Git patch result")
        elif spec["result"]["kind"] == "sandbox_artifacts":
            if "sandbox_manifest" not in named or "answer" in scoring:
                raise ValueError("Target requires a named sandbox manifest result")
        elif spec["result"]["kind"] == "env_artifacts":
            artifact_name = spec["result"]["artifact_name"]
            if artifact_name not in named or "answer" in scoring:
                raise ValueError("Target requires the declared interactive environment artifact")
        elif "answer" not in scoring or "git_patch" in named or "sandbox_manifest" in named:
            raise ValueError("Target requires a text result")
    return scoring


def _incomplete_execution_manifest(manifest):
    return manifest is not None and (not isinstance(manifest, dict) or manifest.get("complete") is not True)


def _validate_execution_artifacts(directory, references):
    if directory is None:
        return
    for ref in references:
        if artifact_digest(directory, ref["path"]) != ref["sha256"]:
            raise ValueError("Target artifact digest changed")


def _observed_tokens(calls, *, all_attempts):
    executes = [call for call in calls if call["stage"] == "execute"]
    if not all_attempts:
        executes = executes[-1:]
    total = 0
    for call in executes:
        receipt = call["result"] if call["result"] is not None else call["failure_facts"]
        normalized, _ = _billing_receipt(receipt.get("token_usage"))
        usage = normalized.get("usage") or {}
        for key in ("input_tokens", "output_tokens"):
            value = usage.get(key)
            if (isinstance(value, int) and not isinstance(value, bool)) and value >= 0:
                total += value
    return total


def operator_feedback(report: dict) -> dict | None:
    """Allowlist Validation feedback; Test is never an operator input."""
    if report["split"] == "test":
        return None
    if report["split"] == "train":
        feedback = copy.deepcopy(report)
        for item in feedback["items"]:
            # Grading-service diagnostics may contain private answers/configuration.
            if item.get("failed_stage") == "grade":
                item["reason"] = "Grading failed; private grading diagnostics withheld"
            item["calls"] = [call for call in item["calls"] if call["stage"] == "execute"]
            if isinstance(item.get("public_feedback"), dict):
                item["public_feedback"].pop("execution_artifacts", None)
        return feedback
    visible = {
        key: copy.deepcopy(report[key])
        for key in ("evaluation_id", "snapshot_id", "split", "metrics", "complete", "coverage")
    }
    public = [
        {key: copy.deepcopy(item[key]) for key in ("task_id", "repetition", "public_feedback")}
        for item in report["items"]
        if isinstance(item.get("public_feedback"), dict)
    ]
    if public:
        visible["public_feedback"] = public
    return visible


def validation_feedback(report):
    """Validation scores for Gate; private answers, outputs and grading diagnostics stay hidden."""
    if report["split"] != "val":
        raise ValueError("Gate projection requires a Validation report")
    result = operator_feedback(report)
    result["conditions"] = copy.deepcopy(report["conditions"])
    conditions = report["conditions"]
    default_complete = not (conditions.get("require_all_attempted") or conditions.get("require_all_graded"))
    executes = (call for item in report["items"] for call in item["calls"])
    usage = (
        _billing_receipt((call.get("result") or call.get("failure_facts", {})).get("token_usage"))[0]
        for call in executes
        if call["stage"] == "execute"
    )
    result["usage_complete"] = all(receipt.get("complete", default_complete) for receipt in usage)
    result["items"] = [
        {key: copy.deepcopy(item[key]) for key in ("task_id", "repetition", "status", "scores")}
        for item in report["items"]
    ]
    return result


def _prior_item_facts(saved, task_id, repetition):
    matches = []
    for fact in saved:
        item = fact.get("item", {})
        if fact.get("task_id", item.get("task_id")) == task_id:
            if fact.get("repetition", item.get("repetition")) == repetition:
                matches.append(fact)
    return matches


class Evaluator:
    def __init__(
        self,
        tasks: tuple[Task, ...],
        target: TargetAdapter,
        benchmark: Benchmark,
        save: Callable[[dict], None],
        *,
        prepared: PreparedBenchmark,
        primary_metric=None,
        usage_meter=None,
        call_runner=None,
        parallel_runner=None,
        wall_clock=time.time,
        clock=time.monotonic,
        sleep=time.sleep,
        jitter=random.uniform,
        retry_policy: RetryPolicy | None = None,
        cancel_token: CancelToken | None = None,
    ):
        ids = [task.task_id for task in tasks]
        if len(ids) != len(set(ids)) or any(
            not task.task_id or not task.content_id or task.split not in ("train", "val", "test") for task in tasks
        ):
            raise ValueError("Invalid or overlapping dataset membership")
        self.usage_meter = usage_meter
        self.call_runner, self.recorder, self.wall_clock = call_runner, save, wall_clock
        archive = getattr(save, "archive", None)
        self.artifact_directory = archive.directory if archive is not None else None
        self.parallel_runner, self._parallel_mode = parallel_runner, False
        self.halt_callback = None
        self.tasks = copy.deepcopy(tasks)
        self.target, self.benchmark = target, benchmark
        self.declaration = copy.deepcopy(prepared["conditions"])
        self._component_modes = (self.declaration.get("grading") or {}).get("component_metering", {})
        conditions = self.declaration.get("execution", {})
        self.execution_spec = execution_spec(conditions)
        self.explicit_execution = bool({"workspace", "result"} & conditions.keys())
        for task in self.tasks:
            validate_execution_input(self.execution_spec, task.execution_input)
        validate_metrics(self.declaration["metrics"])
        self.primary_metric = primary_metric or self.declaration["primary_metric"]
        if self.primary_metric not in self.declaration["metrics"]:
            raise ValueError("Evaluation primary metric is not declared by Benchmark")
        self.grading_timeout = getattr(benchmark, "grading_timeout", DEFAULT_GRADING_TIMEOUT)

        def save_fact(fact):
            return save(_json(fact))

        self.save = save_fact
        self.clock, self.sleep, self.jitter = clock, sleep, jitter
        self.retry_policy = retry_policy
        self.cancel_token = cancel_token
        self._val_conditions = {}

    def evaluate(self, **options) -> EvalReport:
        """Evaluate one plan; iterate exposes the same plan for shared scheduling."""
        steps = self.iterate(**options)
        try:
            try:
                factories = next(steps)
            except StopIteration as completed:
                return completed.value
            items = self.parallel_runner(factories, limit=options.get("parallelism", 1))
            try:
                steps.send(items)
            except StopIteration as completed:
                return completed.value
            raise RuntimeError("Evaluation yielded more than one item batch")
        finally:
            steps.close()

    def _failure_scores(self):
        return {name: metric["failure_score"] for name, metric in self.declaration["metrics"].items()}

    def _scores(self, scores, *, declaration=None):
        required = self.declaration["metrics"] if declaration is None else declaration
        if (
            not isinstance(scores, dict)
            or scores.keys() != required.keys()
            or not all(_finite(value) for value in scores.values())
        ):
            raise ValueError("Invalid required metrics")

    def _item(self, *args, **kwargs):
        steps = self._item_steps(*args, **kwargs)
        try:
            next(steps)
        except StopIteration as end:
            return end.value
        finally:
            steps.close()
        raise RuntimeError("Cooperative evaluation requires the managed scheduler")

    def _conditions_tasks(self, split, task_ids):
        tasks = [task for task in self.tasks if task.split == split]
        if split not in ("train", "val", "test"):
            raise ValueError("Unknown split")
        if task_ids is not None:
            if (
                split != "train"
                or len(set(task_ids)) != len(task_ids)
                or not set(task_ids) <= {task.task_id for task in tasks}
            ):
                raise ValueError("Only a valid Train subset may be selected")
            tasks = [task for task in tasks if task.task_id in task_ids]
        return tasks

    def conditions(
        self,
        split,
        *,
        task_ids=None,
        repetitions=1,
        seed=None,
        execution_timeout=None,
        grading_timeout=None,
        include_execution_inputs=False,
    ):
        """Return the conditions used by evaluation without dispatching a call."""
        tasks = self._conditions_tasks(split, task_ids)
        if execution_timeout is None:
            execution_timeout = self.target.execution_timeout
        if grading_timeout is None:
            grading_timeout = self.grading_timeout
        failure_scores = self._failure_scores()
        conditions = _json(
            dict(
                tasks=[(t.task_id, t.content_id) for t in tasks],
                repetitions=repetitions,
                seed=seed,
                grader=self.declaration["grader_id"],
                runtime=self.declaration["runtime_id"],
                primary_metric=self.primary_metric,
                metrics=self.declaration["metrics"],
                grading_metering=self.declaration["grading_metering"],
                execution_tokens_all_attempts=bool(getattr(self.target, "usage_metric", None)),
                failure_scores=failure_scores,
                execution_timeout=execution_timeout,
                grading_timeout=grading_timeout,
            )
        )
        if include_execution_inputs:
            inputs = []
            for task in tasks:
                value = task.public_input
                if task.execution_input is not None:
                    value = dict(
                        public_input=value,
                        execution_input=task.execution_input,
                        execution=self.execution_spec,
                    )
                inputs.append([task.task_id, _identity(value)])
            conditions["execution_inputs"] = inputs
        if getattr(self.target, "allow_failure_scores", False):
            conditions["require_all_attempted"] = True
        elif getattr(self.target, "requires_usage", False):
            conditions["require_all_graded"] = True
        for kind in TASK_EXECUTION_FAILURE_KINDS:
            field = f"score_on_{kind}"
            if getattr(self.target, field, False):
                conditions[field] = True
        if not conditions["metrics"] or any(
            not isinstance(name, str)
            or not name
            or definition.get("direction") not in ("minimize", "maximize")
            or not definition.get("unit")
            or not definition.get("aggregation")
            for name, definition in conditions["metrics"].items()
        ):
            raise ValueError("Invalid metric definitions")
        return conditions

    def iterate(
        self,
        *,
        run_id: str,
        evaluation_id: str,
        snapshot_id: str,
        split: str,
        task_ids: tuple[str, ...] | None = None,
        attempt_id: str | None = None,
        repetitions: int = 1,
        parallelism: int = 1,
        recovery: Recovery | None = None,
        execution_timeout=None,
        grading_timeout=None,
        total_timeout=None,
        run_deadline=None,
        seed=None,
        include_execution_inputs=False,
        recover_from: str | None = None,
        cancelled=lambda: False,
        _cooperative=False,
    ):
        """Schedule an evaluation, optionally reusing committed grades for a continuing run."""
        recovery = recovery if recovery is not None else Recovery()
        if not (isinstance(parallelism, int) and not isinstance(parallelism, bool)) or parallelism < 1:
            raise ValueError("Evaluation parallelism must be a positive integer")
        self._parallel_mode = parallelism > 1 or _cooperative
        if self._parallel_mode and (self.parallel_runner is None or not hasattr(self.call_runner, "iterate")):
            raise ValueError("Parallel evaluation requires a managed cooperative runner")
        tasks = self._conditions_tasks(split, task_ids)
        target_metering = getattr(self.target, "metering", "none")
        execution_timeout = self.target.execution_timeout if execution_timeout is None else execution_timeout
        grading_timeout = self.grading_timeout if grading_timeout is None else grading_timeout
        limits_error = "Invalid evaluation limits"
        if not (isinstance(repetitions, int) and not isinstance(repetitions, bool)) or repetitions < 1:
            raise ValueError(limits_error)
        if (
            not (isinstance(recovery.max_retries, int) and not isinstance(recovery.max_retries, bool))
            or recovery.max_retries < 0
        ):
            raise ValueError(limits_error)
        if any(not _finite(v) or v <= 0 for v in (execution_timeout, grading_timeout)):
            raise ValueError(limits_error)
        if any(not _finite(v) or v < 0 for v in (recovery.initial_delay, recovery.max_delay)):
            raise ValueError(limits_error)
        if total_timeout is not None and (not _finite(total_timeout) or total_timeout <= 0):
            raise ValueError(limits_error)
        if run_deadline is not None and not _finite(run_deadline):
            raise ValueError("Invalid run deadline")
        if not all(isinstance(v, str) and v for v in (run_id, evaluation_id, snapshot_id)):
            raise ValueError("Missing evaluation identity")
        if recover_from is not None:
            if split not in ("train", "val", "test"):
                raise ValueError("Recovery requires a Train, Validation, or Test evaluation")
            if not isinstance(recover_from, str) or not recover_from.strip() or recover_from == evaluation_id:
                label = "Validation" if split == "val" else split.title()
                raise ValueError(f"{label} recovery requires a distinct source evaluation ID")
            if split == "train" and (not isinstance(attempt_id, str) or not attempt_id.strip()):
                raise ValueError("Train recovery requires a managed attempt ID")
            if split == "val" and attempt_id is not None:
                raise ValueError("Validation recovery cannot replace a Gate evaluation")
        start = self.clock()
        started_at = self.wall_clock()
        deadline_epoch = min(
            started_at + total_timeout if total_timeout is not None else math.inf,
            run_deadline if run_deadline is not None else math.inf,
        )
        conditions = self.conditions(
            split,
            task_ids=task_ids,
            repetitions=repetitions,
            seed=seed,
            execution_timeout=execution_timeout,
            grading_timeout=grading_timeout,
            include_execution_inputs=include_execution_inputs,
        )
        if split == "val":
            fixed = self._val_conditions.setdefault(run_id, copy.deepcopy(conditions))
            if fixed != conditions:
                raise ValueError("Validation settings must remain fixed within a run")
        plan = dict(
            run_id=run_id,
            evaluation_id=evaluation_id,
            snapshot_id=snapshot_id,
            attempt_id=attempt_id,
            split=split,
            conditions=conditions,
            conditions_id=_identity(conditions),
            recovery=asdict(recovery),
            total_timeout=total_timeout,
            run_deadline=run_deadline,
        )
        if parallelism > 1:
            plan["parallelism"] = parallelism
        recovered = {}
        if recover_from is not None:
            if not hasattr(self.recorder, "recovery_items"):
                label = "Validation" if split == "val" else split.title()
                raise ValueError(f"{label} recovery requires an evaluation archive")
            plan["recovered_from"] = recover_from
            recovered = self.recorder.recovery_items(plan)
        saved = self.recorder.load(evaluation_id) if hasattr(self.recorder, "load") else []
        if saved:
            original = saved[0]
            if (
                original["kind"] != "plan"
                or original.get("recovered_from") != recover_from
                or any(original[k] != v for k, v in plan.items())
            ):
                raise ValueError("Evaluation identity conflicts with its persisted plan")
            started_at, deadline_epoch = original["started_at"], original["deadline_epoch"]
            plan = {key: value for key, value in original.items() if key != "kind"}
            if saved[-1]["kind"] == "report":
                validate_report(saved[-1]["report"])
                emit(
                    "evaluation_reused",
                    evaluation_id=evaluation_id,
                    **({"attempt_id": attempt_id} if attempt_id is not None else {}),
                )
                return copy.deepcopy(saved[-1]["report"])
        else:
            plan.update(
                started_at=started_at,
                deadline_epoch=deadline_epoch if math.isfinite(deadline_epoch) else None,
            )
            self.save(dict(kind="plan", **plan))
        terminal_items = {
            (fact["item"]["task_id"], fact["item"]["repetition"]): fact["item"]
            for fact in saved
            if fact["kind"] == "item"
        }
        for (task_id, repetition), item in recovered.items():
            prior = _prior_item_facts(saved, task_id, repetition)
            if prior:
                if len(prior) != 1 or terminal_items.get((task_id, repetition)) != item:
                    raise ValueError(f"Recovered {split.title()} item conflicts with its persisted fact")
            else:
                self.save(dict(kind="item", **plan, item=item))
                terminal_items[task_id, repetition] = item
        deadline = start + max(0, deadline_epoch - self.wall_clock()) if deadline_epoch is not None else math.inf

        failure_scores = conditions["failure_scores"]
        items = []
        stopped = False
        cases = [(task, repetition) for task in tasks for repetition in range(repetitions)]
        pending = [(task, repetition) for task, repetition in cases if (task.task_id, repetition) not in terminal_items]
        binder = None
        if pending:
            binder = getattr(self.call_runner, "bind_snapshot", None) or getattr(self.target, "bind_snapshot", None)
        session_ctx = binder(snapshot_id, split) if callable(binder) else contextlib.nullcontext()
        with session_ctx:
            if self._parallel_mode:
                parallel_stopped = [False]

                def item_steps(task, repetition):
                    item = dict(
                        task_id=task.task_id,
                        repetition=repetition,
                        snapshot_id=snapshot_id,
                        calls=[],
                        status="not_started",
                    )
                    prior = _prior_item_facts(saved, task.task_id, repetition)

                    def cancelled_item():
                        return cancelled() or parallel_stopped[0]

                    try:
                        if prior or (not cancelled_item() and self.clock() < deadline):
                            timeouts = _ItemTimeouts(deadline, execution_timeout, grading_timeout)
                            halt = yield from self._item_steps(
                                replace(task, repetition=repetition, seed=seed),
                                item,
                                plan,
                                recovery,
                                timeouts,
                                cancelled_item,
                                target_metering,
                                prior,
                            )
                            parallel_stopped[0] = parallel_stopped[0] or halt
                            if halt and self.halt_callback is not None:
                                self.halt_callback()
                        if item["status"] == "graded":
                            item["score_source"] = "graded"
                        else:
                            item.update(scores=copy.deepcopy(failure_scores), score_source="failure")
                            item.setdefault("reason", "Evaluation stopped before this item started")
                        self.save(dict(kind="item", **plan, item=_json(item)))
                        return item
                    except BaseException:
                        parallel_stopped[0] = True
                        if self.halt_callback is not None:
                            self.halt_callback()
                        raise

                if pending:
                    factories = [
                        lambda task=task, repetition=repetition: item_steps(task, repetition)
                        for task, repetition in pending
                    ]
                    completed = yield factories
                    terminal_items.update({(item["task_id"], item["repetition"]): item for item in completed})
                items = [copy.deepcopy(terminal_items.get((task.task_id, repetition))) for task, repetition in cases]
            for task in () if self._parallel_mode else tasks:
                for repetition in range(repetitions):
                    item = dict(
                        task_id=task.task_id,
                        repetition=repetition,
                        snapshot_id=snapshot_id,
                        calls=[],
                        status="not_started",
                    )
                    terminal = terminal_items.get((task.task_id, repetition))
                    if terminal is not None:
                        items.append(copy.deepcopy(terminal))
                        continue
                    prior = _prior_item_facts(saved, task.task_id, repetition)
                    if not stopped and not prior:
                        stopped = cancelled() or self.clock() >= deadline
                    if not stopped:
                        timeouts = _ItemTimeouts(deadline, execution_timeout, grading_timeout)
                        stopped = self._item(
                            replace(task, repetition=repetition, seed=seed),
                            item,
                            plan,
                            recovery,
                            timeouts,
                            cancelled,
                            target_metering,
                            prior,
                        )
                    if item["status"] == "graded":
                        item["score_source"] = "graded"
                    else:
                        item.update(scores=copy.deepcopy(failure_scores), score_source="failure")
                        item.setdefault("reason", "Evaluation stopped before this item started")
                    items.append(item)
                    self.save(dict(kind="item", **plan, item=_json(item)))
        statuses = [item.get("status") for item in items]
        if None in statuses:
            raise ValueError("Missing evaluation item status")
        graded_count = statuses.count("graded")
        scores = [item.get("scores") for item in items]
        metrics = aggregate_scores(conditions["metrics"], scores)
        if metrics:
            self._scores(metrics)
        report = dict(
            **plan,
            items=items,
            metrics=metrics,
            planned=len(items),
            valid=graded_count,
            errors=statuses.count("error"),
            cancelled=statuses.count("cancelled"),
            not_started=statuses.count("not_started"),
            complete=evaluation_complete(conditions, items),
            failure_scored=len(items) - graded_count,
            coverage=graded_count / len(items) if items else 0,
            denominator=len(scores),
            elapsed=self.wall_clock() - started_at,
            warning=None if graded_count == len(items) and items else "Incomplete scoring coverage",
            missing_policy="failure_score",
        )
        report.update(verdict_summary_from_items(items, self.primary_metric))
        validate_report(report)
        self.save(dict(kind="report", report=_json(report)))
        return report

    def _item_steps(
        self,
        task,
        item,
        plan,
        recovery,
        timeouts,
        cancelled,
        target_metering,
        prior=(),
    ):
        deadline = timeouts.deadline
        execution_timeout = timeouts.execution
        grading_timeout = timeouts.grading
        stage, output = "execute", None
        retries = 0
        previous_calls = {f["call"]["ordinal"]: f["call"] for f in prior if f["kind"] == "call"}
        previous_starts = {f["ordinal"]: f for f in prior if f["kind"] == "call_started"}
        previous_recoveries = {f["after_call"]: f for f in prior if f["kind"] == "recovery" and "after_call" in f}
        while True:
            ordinal = len(item["calls"])
            replay = previous_calls.get(ordinal)
            pending = previous_starts.get(ordinal)
            fresh_call = replay is None and pending is None
            is_cancelled = cancelled() or (self.cancel_token is not None and self.cancel_token.is_cancelled)
            if fresh_call and (is_cancelled or self.clock() >= deadline):
                item.update(status="cancelled", reason="cancelled or deadline", retries=retries)
                return True
            conditions = plan["conditions"]
            if self.usage_meter is not None and replay is None and pending is None:
                try:
                    self.usage_meter.check_budget()
                except BudgetExhausted:
                    item.update(status="cancelled", reason="budget_exhausted", retries=retries)
                    return True
            started = self.clock()
            timeout = min(execution_timeout if stage == "execute" else grading_timeout, deadline - started)
            failure = None
            execution_id = "evaluation:" + _identity(
                [plan["run_id"], plan["evaluation_id"], task.task_id, task.repetition, ordinal]
            )
            if replay is None and pending is None:
                self.save(
                    dict(
                        kind="call_started",
                        **plan,
                        task_id=task.task_id,
                        repetition=task.repetition,
                        ordinal=ordinal,
                        stage=stage,
                        retries=retries,
                        execution_id=execution_id,
                        call_started_at=self.wall_clock(),
                    )
                )
            result = None
            try:
                if replay is not None:
                    if replay["stage"] != stage:
                        raise ValueError("Saved call stage is inconsistent")
                    if replay["error"] is not None:
                        raise AdapterError(
                            replay["error"],
                            retryable=replay["retryable"],
                            fatal=replay.get("fatal", False),
                            cancelled=replay.get("cancelled", False),
                            wait=replay.get("wait", 0),
                            facts=replay["failure_facts"],
                        )
                    result = copy.deepcopy(replay["result"])
                elif pending is not None:
                    if self.call_runner is None:
                        raise ExecutionUncertain("Old evaluation call requires execution ownership verification")
                    result = self.call_runner.recover(execution_id)
                elif self.call_runner is not None:
                    retry_options = (
                        dict(
                            previous_failures=[
                                copy.deepcopy(c["failure_facts"])
                                for c in item["calls"]
                                if c["stage"] == "execute" and c["error"]
                            ]
                        )
                        if (stage == "execute" and hasattr(self.target, "execute_with_recovery"))
                        else {}
                    )
                    arguments = (
                        stage,
                        copy.deepcopy(task),
                        copy.deepcopy(output),
                        plan["snapshot_id"],
                        timeout,
                        execution_id,
                    )
                    options = dict(deadline=plan["deadline_epoch"], **retry_options)
                    if self._parallel_mode:
                        result = yield from self.call_runner.iterate(*arguments, **options, cancelled=cancelled)
                    else:
                        result = self.call_runner.run(*arguments, **options)
                elif stage == "execute":
                    if hasattr(self.target, "execute_with_recovery"):
                        result = self.target.execute_with_recovery(
                            plan["snapshot_id"],
                            copy.deepcopy(task),
                            timeout=timeout,
                            previous_failures=[
                                copy.deepcopy(c["failure_facts"])
                                for c in item["calls"]
                                if c["stage"] == "execute" and c["error"]
                            ],
                        )
                    else:
                        result = self.target.execute(plan["snapshot_id"], copy.deepcopy(task), timeout=timeout)
                else:
                    result = self.benchmark.grade(copy.deepcopy(task), copy.deepcopy(output), timeout=timeout)
                if stage == "execute":
                    result = _json(result)
                    scoring_input = _execution_result(
                        result,
                        task,
                        plan["snapshot_id"],
                        self.target,
                        spec=self.execution_spec if self.explicit_execution else None,
                    )
                    if replay is not None and result.get("scoring_input") != scoring_input:
                        raise ExecutionUncertain("Saved execution scoring input disagrees with its receipt")
                    try:
                        _validate_execution_artifacts(self.artifact_directory, scoring_input["artifacts"])
                    except (OSError, ValueError) as exc:
                        if replay is not None:
                            raise ExecutionUncertain("Saved Target evidence is invalid") from exc
                        facts = dict(result, rejected_artifacts=result["artifacts"], artifacts=[])
                        raise AdapterError(f"Invalid Target evidence: {exc}", facts=facts) from exc
                    result["scoring_input"] = scoring_input
                else:
                    result = _json(result)
                    if (
                        not isinstance(result, dict)
                        or result.keys() - {"scores", "artifacts", "public_feedback", "token_usage"}
                        or not _artifact_references(result.get("artifacts"))
                    ):
                        raise ValueError("Grading requires a TaskScore with scores and artifact references")
                    if "public_feedback" in result and not isinstance(result["public_feedback"], dict):
                        raise ValueError("Public grading feedback must be an explicit object")
                    feedback = result.get("public_feedback", {})
                    if "execution_artifacts" in feedback:
                        publications = feedback.pop("execution_artifacts")
                        if task.split == "train":
                            if not isinstance(publications, dict) or any(
                                not name.strip() or not isinstance(content, str)
                                for name, content in publications.items()
                            ):
                                raise ValueError("Public execution evidence must map names to text")
                            from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

                            secrets = secrets_from()
                            feedback["execution_artifacts"] = {
                                name: redact_text(content, secrets)
                                for name, content in publications.items()
                                if redact_text(name, secrets) == name
                            }
                    if "token_usage" in result:
                        billing, valid_billing = _stage_receipt(
                            result["token_usage"], stage, conditions["grading_metering"]["mode"], self._component_modes
                        )
                        if not valid_billing or not isinstance(result["token_usage"], dict):
                            billing["complete"] = False
                            raise AdapterError(
                                "Invalid grade usage receipt",
                                facts={"token_usage": billing},
                            )
                    self._scores(
                        result.get("scores"),
                        declaration={
                            name: definition
                            for name, definition in conditions["metrics"].items()
                            if definition["source"] == "benchmark"
                        },
                    )
            except BudgetExhausted:
                item.update(status="cancelled", reason="budget_exhausted", retries=retries)
                return True
            except (ValueError, TypeError) as exc:
                facts = (
                    {"token_usage": result["token_usage"]}
                    if isinstance(result, dict) and "token_usage" in result
                    else {}
                )
                failure = AdapterError(f"Invalid {stage} result: {exc}", facts=facts)
                result = None
            except TimeoutError as exc:
                failure = AdapterError(f"{stage} timed out: {exc}", retryable=False, fatal=False)
                result = None
            except AdapterError as exc:
                failure = exc
                result = None
            check_timeout = fresh_call and not getattr(self.call_runner, "enforces_timeout", False)
            if check_timeout and self.clock() - started > timeout and failure is None:
                failure = AdapterError("Adapter exceeded its time limit", fatal=True)
            call = dict(
                stage=stage,
                ordinal=len(item["calls"]),
                elapsed=self.clock() - started,
                result=result,
                error=str(failure) if failure else None,
                retryable=failure.retryable if failure else False,
                fatal=failure.fatal if failure else False,
                cancelled=failure.cancelled if failure else False,
                wait=failure.wait if failure else 0,
                failure_facts=failure.facts if failure else {},
            )
            if replay is None and self.call_runner is not None:
                execution = getattr(self.call_runner, "last_execution", None)
                if execution is not None:
                    call["execution"] = execution
            call = copy.deepcopy(replay) if replay is not None else call
            emit(
                "evaluation_call_reused" if replay is not None else "evaluation_call_completed",
                evaluation_id=plan["evaluation_id"],
                task_id=task.task_id,
                stage=stage,
                execution_id=execution_id,
                ordinal=ordinal,
                error=call["error"],
                **({"attempt_id": plan["attempt_id"]} if plan["attempt_id"] is not None else {}),
            )
            item["calls"].append(call)
            if replay is None:
                self.save(
                    dict(
                        kind="call",
                        **plan,
                        task_id=task.task_id,
                        repetition=item["repetition"],
                        call=_json(call),
                    )
                )
            usage_source = result if result is not None else (failure.facts if failure else {})
            if self.usage_meter is not None:
                component = self.target if stage == "execute" else self.benchmark
                metering = (
                    target_metering
                    if stage == "execute"
                    else conditions["grading_metering"]["mode"]
                )
                report_usage, _ = _stage_receipt(
                    usage_source.get("token_usage"), stage, metering, self._component_modes
                )
                receipts = report_usage.get("components")
                receipts = receipts if receipts is not None else [dict(id=None, receipt=report_usage)]
                for receipt_part in receipts:
                    report_usage = receipt_part["receipt"]
                    suffix = "" if receipt_part["id"] is None else ":component:" + receipt_part["id"]
                    self.usage_meter.record(
                        f"{plan['evaluation_id']}:{task.task_id}:{task.repetition}:{len(item['calls'])}" + suffix,
                        CallContext(
                            plan["run_id"],
                            "target_usage" if stage == "execute" else "grading_usage",
                            stage,
                            attempt_id=plan["attempt_id"],
                            evaluation_id=plan["evaluation_id"],
                            snapshot_id=plan["snapshot_id"],
                            task_id=task.task_id,
                        ),
                        report_usage.get("usage"),
                        provider=report_usage.get("provider", getattr(component, "usage_provider", "")),
                        model=report_usage.get("model", getattr(component, "usage_model", "")),
                        granularity=report_usage.get("granularity", "aggregate"),
                        call_count=report_usage.get("call_count"),
                        scope_id=report_usage.get("scope_id"),
                        normalization=report_usage.get("normalization"),
                        complete=report_usage.get("complete", True) is True,
                        metering=receipt_part.get("metering", metering),
                        deterministic_grading=stage == "grade" and conditions["grading_metering"]["no_model"],
                        **({"role_usage": report_usage["role_usage"]} if report_usage.get("role_usage") else {}),
                    )
            if failure is None:
                if stage == "execute":
                    output, stage = result["scoring_input"], "grade"
                    continue
                scores = dict(result["scores"])
                for name, definition in conditions["metrics"].items():
                    if definition["source"] == "observed_execution_tokens":
                        scores[name] = _observed_tokens(
                            item["calls"],
                            all_attempts=conditions["execution_tokens_all_attempts"],
                        )
                item.update(status="graded", scores=scores, retries=retries)
                if isinstance(result.get("public_feedback"), dict):
                    item["public_feedback"] = copy.deepcopy(result["public_feedback"])
                return False
            retry_excluded = self.retry_policy is not None and self.retry_policy.is_excluded_kind(
                failure.facts.get("failure_kind") if isinstance(failure.facts, dict) else None,
                str(failure),
            )
            terminal_failure = failure.cancelled or failure.fatal or retry_excluded
            if terminal_failure or not failure.retryable or retries >= recovery.max_retries:
                manifest = failure.facts.get("execution_artifacts")
                if stage == "execute" and _incomplete_execution_manifest(manifest):
                    item["evidence_incomplete"] = True
                if stage == "grade" and isinstance(failure.facts.get("public_feedback"), dict):
                    feedback = _json(failure.facts["public_feedback"])
                    feedback.pop("execution_artifacts", None)
                    item["public_feedback"] = feedback
                item.update(
                    status="cancelled" if failure.cancelled else "error",
                    reason=str(failure),
                    failure_kind="facility"
                    if failure.fatal
                    else (
                        "cancelled"
                        if failure.cancelled
                        else ("permanent" if (retry_excluded or not failure.retryable) else "retry_exhausted")
                    ),
                    failed_stage=stage,
                    retries=retries,
                )
                kind = failure.facts.get("task_failure_kind")
                exhausted = kind != "execution_timeout" or (not retry_excluded and retries == recovery.max_retries)
                if kind in TASK_EXECUTION_FAILURE_KINDS and exhausted:
                    scored_failure = dict(item, failure_kind=kind)
                    if scored_task_execution_failure(conditions, scored_failure):
                        item["failure_kind"] = kind
                return failure.cancelled or failure.fatal
            restored_recovery = previous_recoveries.get(ordinal)
            if restored_recovery is not None:
                retries = restored_recovery["retry"]
                if ordinal + 1 not in previous_starts:
                    sleep_sec = min(
                        max(0, restored_recovery["wake_at"] - self.wall_clock()),
                        max(0, deadline - self.clock()),
                    )
                    if self.cancel_token is not None and self.sleep is time.sleep:
                        slept = self.cancel_token.sleep(sleep_sec)
                        if not slept or self.cancel_token.is_cancelled:
                            item.update(
                                status="cancelled",
                                reason=self.cancel_token.reason or "cancelled",
                                failure_kind="cancelled",
                                failed_stage=stage,
                                retries=retries,
                            )
                            return True
                    else:
                        self.sleep(sleep_sec)
                        if self.cancel_token is not None and self.cancel_token.is_cancelled:
                            item.update(
                                status="cancelled",
                                reason=self.cancel_token.reason or "cancelled",
                                failure_kind="cancelled",
                                failed_stage=stage,
                                retries=retries,
                            )
                            return True
                continue
            wait = max(
                failure.wait,
                self.jitter(0, min(recovery.max_delay, recovery.initial_delay * 2 ** min(retries, 1023))),
            )
            if not _finite(wait) or wait < 0:
                raise ValueError("Invalid adapter retry delay")
            retries += 1
            self.save(
                dict(
                    kind="recovery",
                    **plan,
                    task_id=task.task_id,
                    repetition=item["repetition"],
                    retry=retries,
                    after_call=ordinal,
                    wake_at=self.wall_clock() + wait,
                    wait=wait,
                    reason=str(failure),
                )
            )
            emit(
                "evaluation_retry",
                evaluation_id=plan["evaluation_id"],
                task_id=task.task_id,
                execution_id=execution_id,
                next_ordinal=ordinal + 1,
                reason=str(failure),
            )
            sleep_sec = min(wait, max(0, deadline - self.clock()))
            if self.cancel_token is not None and self.sleep is time.sleep:
                slept = self.cancel_token.sleep(sleep_sec)
                if not slept or self.cancel_token.is_cancelled:
                    item.update(
                        status="cancelled",
                        reason=self.cancel_token.reason or "cancelled",
                        failure_kind="cancelled",
                        failed_stage=stage,
                        retries=retries,
                    )
                    return True
            else:
                self.sleep(sleep_sec)
                if self.cancel_token is not None and self.cancel_token.is_cancelled:
                    item.update(
                        status="cancelled",
                        reason=self.cancel_token.reason or "cancelled",
                        failure_kind="cancelled",
                        failed_stage=stage,
                        retries=retries,
                    )
                    return True


# Deprecated projection import.
gate_feedback = validation_feedback
