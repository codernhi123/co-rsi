# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline DC: https://github.com/suzgunmirac/dynamic-cheatsheet at 5cfe3c37e8e52b1d858d0f3df46e7f17c50991b9."""

from dataclasses import replace

from corsi.substrate.configuration import ConfigurationError, fields
from corsi.substrate.evaluation.evaluator import operator_feedback
from corsi.substrate.metering.llm_meter import BudgetExhausted
from library.algorithms.dynamic_cheatsheet.operators.optimize.curator import SHEET
from library.common.operators._shared.evidence import extract_train_item_evidence

configurable_operators = ("optimize", "filter")


def normalize_config(config):
    return fields(config, {})


def validate_scope(config, scope):
    if set(scope.get("editable", ())) != {SHEET}:
        raise ConfigurationError("scope.editable", f"Dynamic Cheatsheet requires only {SHEET}")


def prepare(config, *, tasks, evaluation_options, **requirements):
    if not {"train", "val"} <= {task.split for task in tasks}:
        raise ConfigurationError("evaluation", "Dynamic Cheatsheet requires Train and Validation")
    if evaluation_options.get("repetitions", 1) != 1:
        raise ConfigurationError("evaluation.repetitions", "Dynamic Cheatsheet requires one repetition")
    return normalize_config(config), {}, False


def _step(runtime, step, parent, task, baseline):
    attempt = f"attempt-{step}"
    runtime.start(attempt, parent=parent, evolution_round=step)
    report = runtime.evaluate(f"{attempt}:train", parent, "train", attempt, (task.task_id,))
    if not report["complete"] or runtime.stop_reason():
        runtime.finish_attempt(attempt, "failed", "Train rollout interrupted", parent=parent)
        return None
    item = operator_feedback(report)["items"][0]
    evidence = extract_train_item_evidence(item)
    trace = evidence["trace"]
    if isinstance(trace, str):
        trace = trace.strip()
    if item["status"] != "graded" or not (evidence["answer"].strip() or trace):
        runtime.finish_attempt(attempt, "failed", "No usable Train output", parent=parent)
        return parent
    output = {key: evidence[key] for key in ("task_prompt", "answer", "trace", "error") if evidence[key]}
    ctx = replace(runtime.context(attempt, baseline=baseline), inputs=dict(
        question=task.public_input, output=output,
    ))
    common = dict(attempt=attempt, parent=parent, ctx=ctx)
    mutation = runtime.call(runtime.operators.optimize, key=f"{attempt}:optimize", stage_input=dict(
        common, diagnosis=None, history=(),
    ))
    candidate = mutation["snapshot_id"]
    if candidate is None:
        runtime.finish_attempt(attempt, "failed", "No valid cheatsheet change", parent=parent)
        return parent
    runtime.record_candidate(attempt, parent, mutation, report)
    decision = runtime.call(runtime.operators.filter, key=f"{attempt}:filter", stage_input=dict(
        common, mutation=mutation, report=report, history=(),
    ))
    if not decision.accepted:
        runtime.finish_attempt(attempt, "rejected_filter", decision.reason, parent=parent, candidate=candidate)
        return parent
    runtime.retain_update(attempt, parent, candidate, "Dynamic Cheatsheet Train update")
    runtime.activate(candidate, key=f"{attempt}:activate")
    return candidate


class Orchestrator:
    @staticmethod
    def run(ctx):
        runtime, root = ctx.runtime, ctx.root
        if SHEET not in runtime.view(root).files:
            raise ValueError(f"Dynamic Cheatsheet requires {SHEET}")
        tasks = [task for task in runtime.tasks if task.split == "train"]
        baseline = runtime.evaluate("baseline", root, "val")
        if not baseline["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        start, state = runtime.import_round("dynamic_cheatsheet")
        current = state["current"] if state else root
        reason = "stream_finished"
        try:
            for step in runtime.rounds("dynamic_cheatsheet", start, limit=min(len(tasks), runtime.max_attempts)):
                if runtime.stop_reason():
                    reason = runtime.stop_reason()
                    break
                updated = _step(runtime, step, current, tasks[step], baseline)
                if updated is None:
                    reason = runtime.stop_reason() or "incomplete_train"
                    break
                runtime.commit_round("dynamic_cheatsheet", step, dict(current=updated), [updated])
                current = updated
            if reason == "stream_finished":
                validation = baseline if current == root else runtime.evaluate("dc:frozen-validation", current, "val")
                if validation["complete"]:
                    return runtime.finish_selected(reason, [current], current,
                                                   selected_evaluation=validation["evaluation_id"])
                reason = runtime.stop_reason() or "incomplete_validation"
        except BudgetExhausted:
            reason = runtime.stop_reason() or "budget_exhausted"
        return runtime.finish_selected(reason, [current], current)
