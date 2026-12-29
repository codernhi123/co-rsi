# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run bounded SkillAdam on paired SearchQA Train batches.

Reference: https://github.com/ruc-datalab/SkillAdam at
b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1.
See skilladam/core/{feedback_loop,edit_budget,momentum}.py.
"""

import json
from pathlib import PurePosixPath

from corsi.algorithm.skilladam.config import normalize_config, prepare, validate_scope
from corsi.algorithm.skilladam.policy import budget, validate_metrics, verdict
from corsi.contracts.models import DiagnoseInput, EditTask, FileAccess
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.operator.shared.evidence import latest_public_task_evidence
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.scope_guard import ScopeGuard

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_scope"]
configurable_operators = ("diagnose", "optimize")


def _attempt(runtime, config, state, step, tasks):
    attempt = f"attempt-{step}"
    parent = state.get("current")
    runtime.start(attempt, parent=parent)
    before = runtime.evaluate(f"{attempt}:parent-train", parent, "train", attempt, tasks)
    if not before.get("complete"):
        raise InvalidEvaluationResult("Incomplete SkillAdam parent batch")
    public = {task.task_id: task.public_input for task in runtime.tasks if task.task_id in tasks}
    path = state.get("path")
    cur_memory = dict(state.get("memory") or {})
    cur_budget = budget(state.get("ema"), config)
    patch_attempts = config.get("patch_attempts")
    train_evidence = tuple(latest_public_task_evidence(operator_feedback(before)["items"], public))
    new_snap, receipt = runtime.edit(
        f"{attempt}:optimize",
        parent,
        runtime.operator_spec("optimize"),
        request=EditTask(
            focus_paths=(path,),
            instruction=f"Update skill {path} using Train evidence and issue memory.",
            stage_notes=dict(
                memory=cur_memory,
                train=train_evidence,
            ),
        ),
        config_override=dict(
            budget=cur_budget,
            patch_attempts=patch_attempts,
        ),
        origin_parent_id=parent,
        slot="optimize",
    )
    patch = runtime.artifact(f"{attempt}:optimize", "skilladam-patch", required=True)
    candidate = new_snap.snapshot_id
    accepted, ema, gains = False, state.get("ema"), {}
    selection = state.get("selection")
    if candidate == parent and not receipt.tool_artifacts:
        runtime.finish_attempt(attempt, "failed", patch["reason"])
    else:
        diff_obj = runtime.state.diff(candidate, against=parent)
        mutation = dict(snapshot_id=candidate, diff=encode(diff_obj.files))
        runtime.record_candidate(attempt, parent, mutation, before, reference_evaluations=[before["evaluation_id"]])
        after = runtime.evaluate(f"{attempt}:candidate-train", candidate, "train", attempt, tasks)
        if not after.get("complete"):
            raise InvalidEvaluationResult("Incomplete SkillAdam candidate batch")
        accepted, ema, gains = verdict(before, after, ema, config)
        runtime.commit_candidate_decision(
            attempt, candidate_id=candidate, status="promoted" if accepted else "rejected",
            reason=f"SkillAdam paired Train metric changes: {gains}",
            candidate_evaluations=[after.get("evaluation_id")], reference_evaluations=[before.get("evaluation_id")],
        )
        if accepted:
            selection = [attempt, after.get("evaluation_id")]
    # The decision is committed before the memory Worker consumes more budget.
    state.update(current=candidate if accepted else parent, selection=selection,
                 ema=ema, failures=0 if accepted else state.get("failures") + 1)
    runtime.checkpoint("skilladam:decision")
    memory = runtime.compute(
        f"{attempt}:memory",
        runtime.operator_spec("diagnose"),
        request=DiagnoseInput(
            parent=runtime.view(parent),
            rollout=before,
            focus_paths=(path,),
            stage_notes=dict(
                memory=cur_memory,
                train=train_evidence,
                gains=dict(gains),
                patch=dict(patch),
            ),
        ),
        config_override=dict(
            budget=cur_budget,
            patch_attempts=patch_attempts,
            step=step,
            accepted=accepted,
        ),
        slot="diagnose",
        role="diagnose",
    )
    return dict(state, memory=json.loads(memory.summary))


class Orchestrator:
    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, ctx.config, ctx.root
        files = runtime.view(root).files
        guard = ScopeGuard(runtime.scope_spec)
        editable = [path for path in files if guard.resolve(path) == FileAccess.EDITABLE]
        paths = [path for path in editable if path.startswith("skills/") and PurePosixPath(path).name == "SKILL.md"]
        if len(paths) != 1 or not files.get(paths[0]).decode("utf-8").strip():
            raise ValueError("SkillAdam requires one nonempty UTF-8 skills/**/SKILL.md")
        tasks = [task.task_id for task in runtime.tasks if task.split == "train"]
        size = config.get("batch_size")
        batches = len(tasks) // size
        baseline = runtime.evaluate("baseline", root, "val")
        if not baseline.get("complete"):
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        validate_metrics(baseline["conditions"]["metrics"], config)
        start, imported = runtime.import_round("skilladam")
        state = imported or dict(current=root, path=paths[0], selection=None, ema=0.0, memory={}, failures=0)
        reason = "stream_finished"
        limit = min(batches, config["max_iterations"], runtime.max_attempts)
        for step in runtime.rounds("skilladam", start, limit=limit):
            if state.get("selection") and step >= config.get("min_iterations"):
                if state.get("failures") >= config.get("max_failures"):
                    reason = "early_stop_consecutive_failures"
                    break
            if runtime.stop_reason() and not runtime.started(f"attempt-{step}"):
                reason = runtime.stop_reason()
                break
            try:
                state = _attempt(runtime, config, state, step, tuple(tasks[step * size:(step + 1) * size]))
                runtime.commit_round("skilladam", step, state, [state.get("current")])
            except BudgetExhausted as exc:
                reason = runtime.stop_reason() or str(exc)
                break
        selection = state.get("selection")
        if selection:
            attempt, evaluation = selection
            return runtime.finish_candidate_search(reason, retained_attempts=[attempt],
                                                   selected_attempt=attempt, evaluation_id=evaluation)
        return runtime.finish_selected(reason, [root], root, selected_evaluation=baseline.get("evaluation_id"))
