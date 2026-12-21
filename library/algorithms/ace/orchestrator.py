# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ACE task stream, reflection rounds and online/offline version selection."""

import json
from dataclasses import replace
from statistics import mean

from corsi.contracts.models import ArtifactRef, OperatorContext, TrainTask
from corsi.kernel.batching import FAILURES
from corsi.orchestration.context import runtime_max_attempts, runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted
from library.common.operators._shared.optimization_object import derive_instruction_defaults

from .config import normalize_ace as normalize_config
from .config import prepare, validate_scope

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_scope"]
RETIRES_ORCHESTRATOR_SEED = True


def derive_operator_defaults(scope, operators):
    derive_instruction_defaults(
        scope,
        operators,
        diagnose_names=(
            {"ace_playbook_reflector"},
            {("library.algorithms.ace.operators.diagnose.ace_playbook_reflector", "ACEPlaybookReflector")},
        ),
        optimize_names=(
            {"ace_playbook_updater"},
            {("library.algorithms.ace.operators.optimize.ace_playbook_updater", "ACEPlaybookUpdater")},
        ),
    )


def _update(runtime, attempt, parent, diagnosis, reflection, rollout, ctx, phase):
    runtime.start(attempt, parent=parent)
    context = replace(ctx, call_id=attempt)
    try:
        common = dict(attempt=attempt, parent=parent, ctx=context)
        mutation = runtime.call(
            runtime.operators.optimize,
            key=f"{attempt}:optimize",
            stage_input=dict(
                common,
                diagnosis=diagnosis,
                history=(),
                inputs=dict(operation=phase),
                artifacts=dict(reflection=reflection),
            ),
        )
        candidate = mutation["snapshot_id"]
        if candidate is None:
            runtime.finish_attempt(
                attempt,
                "no_change",
                "No actual diff",
                parent=parent,
                require_parent_evaluation=False,
            )
            return parent
        runtime.record_candidate(attempt, parent, mutation, rollout)
        decision = runtime.call(
            runtime.operators.filter,
            key=f"{attempt}:filter",
            stage_input=dict(common, mutation=mutation, report=rollout, history=()),
        )
        if not decision.accepted:
            runtime.finish_attempt(attempt, "rejected_filter", decision.reason, parent=parent, candidate=candidate)
            return parent
        runtime.retain_update(attempt, parent, candidate, f"ACE {phase}")
        runtime.activate(candidate, key=f"{attempt}:activate")
        runtime.checkpoint("ace:activated")
        return candidate
    except FAILURES as exc:
        runtime.fail(attempt, str(exc))
    return parent


def _retry_tasks(runtime, ids, reflection):
    tasks = []
    for task in runtime.tasks:
        if task.split != "train" or task.task_id not in ids:
            tasks.append(task)
            continue
        public = dict(task.public_input)
        key = "prompt" if isinstance(public.get("prompt"), str) else "question"
        public[key] = "REFLECTION FROM THE PREVIOUS ATTEMPT:\n" + reflection + "\n" + public[key]
        tasks.append(replace(task, public_input=public))
    return tuple(tasks)


def _step(runtime, config, step, current):
    key = f"ace:step:{step}"
    saved = runtime.load_record(key)
    if saved is not None:
        return saved["current_version"], saved["original_scores"]
    tally_attempt = f"attempt-{step}-tally"
    seed = runtime_seed(runtime, config)
    ctx = OperatorContext(
        call_id=tally_attempt,
        config=dict(step=step, seed=seed + step, ace=json.dumps(dict(config, seed=seed), sort_keys=True)),
    )
    ops = runtime.operators
    tasks = tuple(TrainTask(t.task_id, json.dumps(t.public_input)) for t in runtime.tasks if t.split == "train")
    first_attempt = f"attempt-{step}-reflection-0"
    runtime.start(first_attempt, parent=current)
    try:
        first_report = runtime.call(
            ops.rollout,
            key=f"{first_attempt}:rollout",
            stage_input=dict(attempt=first_attempt, parent=current, tasks=tasks, cached=(), ctx=ctx),
        )
    except FAILURES as exc:
        runtime.fail(first_attempt, str(exc))
        runtime.record(key, dict(current_version=current, original_scores=[]))
        return current, []
    task_ids = tuple(task[0] for task in first_report["conditions"]["tasks"])
    report, diagnosis, evidence, originals = None, None, None, []
    for round_index in range(config["max_reflection_rounds"]):
        attempt = f"attempt-{step}-reflection-{round_index}"
        runtime.start(attempt, parent=current)
        try:
            override = None
            if round_index:
                reflection = runtime.artifact(evidence.call_key, evidence.name, required=True)
                override = _retry_tasks(runtime, task_ids, reflection["reflection"])
            report = (
                first_report
                if not round_index
                else runtime.evaluate(f"{attempt}:train", current, "train", attempt, task_ids, tasks_override=override)
            )
            if not round_index:
                originals = [item["scores"][runtime.config["primary_metric"]] for item in report["items"]]
                runtime.record(f"ace:original:{step}", dict(scores=originals))
            train_inputs = {
                t.task_id: t.public_input
                for t in (runtime.tasks if override is None else override)
                if t.split == "train"
            }
            evidence = ArtifactRef(f"{attempt}:diagnose", "ace-reflection")
            diagnosis = runtime.call(
                ops.diagnose,
                key=evidence.call_key,
                stage_input=dict(
                    attempt=attempt,
                    parent=current,
                    ctx=replace(ctx, call_id=attempt),
                    report=report,
                    inputs=dict(train_inputs=train_inputs),
                ),
            )
            runtime.finish_attempt(
                attempt,
                "no_change",
                "ACE reflection only",
                parent=current,
                require_parent_evaluation=False,
            )
        except FAILURES as exc:
            runtime.fail(attempt, str(exc))
            diagnosis = None
            break
        if all(
            i["status"] == "graded" and i["scores"][runtime.config["primary_metric"]] >= config["success_threshold"]
            for i in report["items"]
        ):
            break
    if diagnosis is not None:
        current = _update(runtime, tally_attempt, current, diagnosis, evidence, report, ctx, "tally")
        if (step + 1) % config["curator_frequency"] == 0:
            current = _update(
                runtime,
                f"attempt-{step}-curate",
                current,
                diagnosis,
                evidence,
                report,
                ctx,
                "curate",
            )
    runtime.record(key, dict(current_version=current, original_scores=originals))
    return current, originals


class ACEOrchestrator:
    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, dict(ctx.config), ctx.root
        count = sum(t.split == "train" for t in runtime.tasks)
        if not count:
            raise ValueError("ACE requires nonempty Train tasks")
        offline = config["mode"] == "offline"
        if offline and not any(t.split == "val" for t in runtime.tasks):
            raise ValueError("Offline ACE requires validation tasks")
        metric = runtime.config["primary_metric"]
        best, best_score, validated = root, None, None
        if offline:
            baseline = runtime.evaluate("baseline", root, "val")
            if not baseline["complete"]:
                return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
            best_score = baseline["metrics"][metric]
            validated = root
        start, state = runtime.import_round("ace")
        current, streamed = root, []
        if state:
            current, best, best_score, validated, streamed = (
                state["current"],
                state["best"],
                state["best_score"],
                state["validated"],
                state["streamed"],
            )
        inherited_scores = list(streamed)
        steps = config["num_epochs"] * ((count + config["batch_size"] - 1) // config["batch_size"])
        cap = runtime_max_attempts(runtime)
        if cap is not None:
            steps = min(steps, cap)
        reason = "stream_finished"
        end = start
        for step in runtime.rounds("ace", start, limit=steps):
            end = step + 1
            stop = runtime.stop_reason()
            if stop:
                reason = stop
                break
            try:
                current, scores = _step(runtime, config, step, current)
                streamed.extend(scores)
                if offline and (step + 1) % config["eval_steps"] == 0:
                    report = runtime.evaluate(f"ace:validation:{step}", current, "val")
                    validated = current
                    if report["complete"] and report["metrics"][metric] > best_score:
                        best, best_score = current, report["metrics"][metric]
                runtime.commit_round(
                    "ace",
                    step,
                    dict(
                        current=current,
                        best=best,
                        best_score=best_score,
                        validated=validated,
                        streamed=streamed,
                        rollout_recorded=bool(scores),
                    ),
                    [current, best],
                )
            except BudgetExhausted as exc:
                current = runtime.version_state()["current_version"]
                reason = str(exc)
                break
        if offline and validated != current and runtime.stop_reason() is None:
            try:
                report = runtime.evaluate("ace:final-validation", current, "val")
            except BudgetExhausted as exc:
                reason = str(exc)
            else:
                if report["complete"] and report["metrics"][metric] > best_score:
                    best, best_score = current, report["metrics"][metric]
        if reason == "stream_finished" and runtime.stop_reason() == "deadline":
            reason = "deadline"
        selected = best if offline else current
        streamed = list(inherited_scores)
        for step in range(start, end):
            record = runtime.load_record(f"ace:original:{step}")
            if record:
                streamed.extend(record["scores"])
        runtime.promote(selected, key="ace:promotion")
        return runtime.finish_selected(
            reason,
            [selected],
            selected,
            ace_mode=config["mode"],
            online_score=mean(streamed) if not offline and streamed else None,
            online_tasks=len(streamed) if not offline else None,
        )


Orchestrator = ACEOrchestrator

configurable_operators = ("rollout", "diagnose", "optimize", "filter")
