# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recoverable SkillOpt patch training with separate current and validation-best skills."""

import json
import random

from corsi.algorithm.skillopt.config import edit_budget, normalize_config, prepare, validate_scope
from corsi.algorithm.skillopt.shared import evidence, texts
from corsi.contracts.models import DiagnoseInput, FilterInput, GateInput
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.context import runtime_max_attempts, runtime_seed
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_scope"]
configurable_operators = ("diagnose", "optimize", "filter")
fixed_operators = {"gate": dict(use="simple_hillclimb_gate", config=dict(strict=True))}
RETIRES_ORCHESTRATOR_SEED = True


def _update(runtime, config, attempt, state, report, phase, **extra):
    key = f"skillopt:{attempt}:result"
    saved = runtime.load_record(key)
    if saved is not None:
        return saved
    parent = state["current"]
    runtime.start(attempt, parent=parent)
    diag_cfg = dict(
        primary_metric=runtime.config["primary_metric"],
        reflection_minibatch_size=int(config["reflection_minibatch_size"]),
        edit_budget=int(config["edit_budget"]),
        success_threshold=float(config["success_threshold"]),
        use_slow_update=bool(config["use_slow_update"]),
        use_meta_skill=bool(config["use_meta_skill"]),
        max_evidence_chars=config.get("max_evidence_chars"),
        phase=phase,
        step=int(extra.get("step", 0)),
    )
    if config.get("seed") is not None:
        diag_cfg["seed"] = int(config["seed"])
    if extra.get("batch_seed") is not None:
        diag_cfg["batch_seed"] = int(extra["batch_seed"])
    stage_notes = dict(
        phase=phase,
        step_buffer=list(state.get("step_buffer", ())),
        meta_skill=state["meta_skill"],
        comparison=list(extra.get("comparison") or ()),
    )
    if extra.get("previous_epoch_id") is not None:
        stage_notes["previous_epoch_id"] = extra["previous_epoch_id"]
    diagnosis = runtime.compute(
        f"{attempt}:diagnose",
        runtime.operator_spec("diagnose"),
        request=DiagnoseInput(
            parent=runtime.view(parent),
            rollout=report,
            stage_notes=stage_notes,
        ),
        slot="diagnose",
        role="diagnose",
        config_override=diag_cfg,
    )
    plan = json.loads(diagnosis.summary)
    result = dict(state, meta_skill=plan["meta_skill"])
    action, scores, patch = "no_change", {}, None
    new_snap, receipt = runtime.edit(
        f"{attempt}:optimize",
        parent,
        runtime.operator_spec("optimize"),
        request=diagnosis,
        origin_parent_id=parent,
        slot="optimize",
        config_override=dict(
            merge_batch_size=int(config["merge_batch_size"]),
            edit_budget=int(config["edit_budget"]),
        ),
    )
    candidate = new_snap.snapshot_id
    if candidate == parent and not receipt.tool_artifacts:
        runtime.finish_attempt(attempt, "no_change", "Empty, invalid or unchanged SkillOpt proposal", parent=parent)
    else:
        diff_obj = runtime.state.diff(candidate, against=parent)
        mutation = dict(snapshot_id=candidate, diff=encode(diff_obj.files))
        runtime.record_candidate(attempt, parent, mutation, report)
        check = runtime.compute(
            f"{attempt}:filter",
            runtime.operator_spec("filter"),
            request=FilterInput(
                parent=runtime.view(parent),
                candidate=runtime.view(candidate),
                diff=diff_obj,
                rollout=report,
            ),
            target_snapshot_id=candidate,
            slot="filter",
            role="filter",
        )
        if not check.accepted:
            runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
        elif phase == "slow" and not config["slow_update_gate_with_selection"]:
            runtime.retain_update(attempt, parent, candidate, "SkillOpt unconditional epoch guidance")
            runtime.activate(candidate, key=f"{attempt}:activate")
            result.update(current=candidate, validation=None)
            action = "force_accept"
        else:
            child, incumbent = runtime.gate_reports(
                attempt,
                parent,
                candidate,
                parent_report=runtime.evaluation_report(state["validation"]) if state["validation"] else None,
                score_train=False,
            )
            decision = runtime.compute(
                f"{attempt}:gate",
                runtime.operator_spec("gate"),
                request=GateInput(candidate_val=child, parent_val=incumbent),
                target_snapshot_id=candidate,
                slot="gate",
                role="gate",
            )
            scores = dict(score_before=incumbent["metrics"][runtime.config["primary_metric"]],
                          score_after=child["metrics"][runtime.config["primary_metric"]])
            action = "accept" if decision.accepted else "reject"
            best_report = runtime.evaluation_report(state["best_validation"])
            if better(runtime, incumbent, best_report):
                result.update(best=parent, best_validation=incumbent["evaluation_id"])
                best_report = incumbent
            if decision.accepted and better(runtime, child, best_report):
                result.update(best=candidate, best_validation=child["evaluation_id"])
            if decision.accepted:
                result.update(current=candidate, validation=child["evaluation_id"])
            else:
                result["validation"] = incumbent["evaluation_id"]
            if phase == "fast":
                patch = runtime.artifact(f"{attempt}:optimize", "skillopt-patch", required=True)
            runtime.record(f"skillopt:{attempt}:decision-state", result)
            runtime.conclude_gate(attempt, parent, candidate, decision, (incumbent, child), accept=decision.accepted)
    if phase == "fast":
        rows = evidence(operator_feedback(report))
        failures = []
        for row in rows:
            if (row["status"] != "graded"
                    or row["scores"][runtime.config["primary_metric"]] <= config["success_threshold"]):
                failures.append(row)
        entry = dict(step=extra.get("step", 0) + 1, action=action, n_total=len(rows), n_fail=len(failures),
                     failure_patterns=plan.get("failure_summary") or [
                         dict(pattern=row["failure_reason"] or "Incorrect answer", task_ids=[row["task_id"]])
                         for row in failures])
        if action == "reject" and patch:
            entry.update(**scores, rejected_edits=patch["edits"])
        result["step_buffer"] = state.get("step_buffer", []) + [entry]
    runtime.record(key, result)
    runtime.checkpoint("skillopt:update-committed")
    return result


def better(runtime, candidate, incumbent):
    metric = runtime.config["primary_metric"]
    a, b = candidate["metrics"][metric], incumbent["metrics"][metric]
    direction = candidate["conditions"]["metrics"][metric]["direction"]
    return a > b if direction == "maximize" else a < b


class Orchestrator:
    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, dict(ctx.config), ctx.root
        texts(runtime.view(root).files)
        baseline = runtime.evaluate("baseline", root, "val")
        if not baseline["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        tasks = [task.task_id for task in runtime.tasks if task.split == "train"]
        if not tasks:
            raise ValueError("SkillOpt requires nonempty Train tasks")
        batches = (len(tasks) + config["batch_size"] - 1) // config["batch_size"]
        steps = batches * config["num_epochs"]
        cap = runtime_max_attempts(runtime)
        if cap is not None:
            steps = min(steps, cap)
        start, imported = runtime.import_round("skillopt")
        state = imported or dict(current=root, validation="baseline", best=root, best_validation="baseline",
                                 previous_epoch=None, step_buffer=[], meta_skill="")
        reason = "stream_finished"
        for step in runtime.rounds("skillopt", start):
            if step >= steps:
                break
            if runtime.stop_reason() and not runtime.started(f"attempt-{step}-fast"):
                reason = runtime.stop_reason()
                break
            saved = runtime.load_record(f"skillopt:step:{step}")
            if saved is not None:
                state = saved
                runtime.commit_round(
                    "skillopt", step, state, [state["current"], state["best"], state["previous_epoch"] or root])
                continue
            epoch, offset = divmod(step, batches)
            base_seed = runtime_seed(runtime, config)
            shuffled = list(tasks)
            random.Random(base_seed + (epoch + 1) * 1000).shuffle(shuffled)
            batch_start = offset * config["batch_size"]
            batch_end = (offset + 1) * config["batch_size"]
            selected = shuffled[batch_start:batch_end]
            try:
                if offset == 0:
                    state = dict(state, step_buffer=[])
                step_config = dict(config, edit_budget=edit_budget(config, step + 1, steps))
                attempt = f"attempt-{step}-fast"
                runtime.start(attempt, parent=state["current"])
                report = runtime.evaluate(f"{attempt}:train", state["current"], "train", attempt, tuple(selected))
                state = _update(runtime, step_config, attempt, state, report, "fast", step=step,
                                batch_seed=base_seed + (epoch + 1) * 1000 + offset + 1)
                if offset == batches - 1:
                    previous = state["previous_epoch"]
                    if previous is not None and (config["use_slow_update"] or config["use_meta_skill"]):
                        sample = list(tasks)
                        random.Random(base_seed + (epoch + 1) * 2000).shuffle(sample)
                        sample = sample[:config["slow_update_samples"]]
                        slow = f"attempt-{step}-slow"
                        runtime.start(slow, parent=state["current"])
                        before = runtime.evaluate(f"{slow}:before", previous, "train", slow, tuple(sample))
                        after = runtime.evaluate(f"{slow}:after", state["current"], "train", slow, tuple(sample))
                        before_rows = evidence(operator_feedback(before))
                        after_rows = evidence(operator_feedback(after))
                        comparison = [dict(previous=a, current=b) for a, b in zip(before_rows, after_rows, strict=True)]
                        state = _update(
                            runtime,
                            config,
                            slow,
                            state,
                            after,
                            "slow",
                            previous_epoch_id=previous,
                            comparison=comparison,
                        )
                    # Upstream persists slow guidance into the epoch's last-step skill file.
                    state = dict(state, previous_epoch=state["current"])
                runtime.record(f"skillopt:step:{step}", state)
                runtime.commit_round(
                    "skillopt", step, state, [state["current"], state["best"], state["previous_epoch"] or root])
            except BudgetExhausted as exc:
                reason = str(exc)
                # A committed Gate can precede the update's final result record.
                pending = runtime.load_record(f"skillopt:{attempt}:decision-state")
                if pending and pending["current"] in runtime.version_state()["population"]:
                    state = pending
                break
        else:
            reason = runtime.stop_reason() or "attempt_limit"
        if state["validation"] is None and not runtime.stop_reason():
            try:
                final = runtime.evaluate("skillopt:final-val", state["current"], "val")
                if final["complete"] and better(runtime, final, runtime.evaluation_report(state["best_validation"])):
                    state = dict(state, best=state["current"], best_validation=final["evaluation_id"])
            except BudgetExhausted as exc:
                reason = str(exc)
        selected = state["best"]
        runtime.promote(selected, key="skillopt:promotion")
        return runtime.finish_selected(reason, [selected], selected)
