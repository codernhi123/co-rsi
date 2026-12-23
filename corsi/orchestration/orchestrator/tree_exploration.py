# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Six-stage multi-parent exploration with a durable, atomic round frontier."""

from dataclasses import asdict, replace

from corsi.contracts.models import AttemptStatus, AttemptSummary, DiagnosisReport, VersionSummary
from corsi.contracts.validation import (
    InvalidOperatorOutput,
    validate_joint_diagnosis,
    validate_train_feedback,
)
from corsi.kernel.batching import FAILURES
from corsi.orchestration.operator.select.greedy_best import best_version
from corsi.substrate.configuration import fields, integer
from corsi.substrate.metering.llm_meter import BudgetExhausted


def normalize_config(config):
    result = fields(config, dict(parents_per_round=4, optimization_workers=4, evaluation_workers=1))
    for key, value in result.items():
        integer(value, key, 1)
    return result


def validate_loop(config, loop):
    from corsi.kernel.scheduling import resolve_scheduling_config

    resolved = resolve_scheduling_config(loop.get("scheduling"))
    needed = max(
        min(config["parents_per_round"], config["optimization_workers"]),
        config["evaluation_workers"],
    )
    if min(resolved.search_frontier, resolved.compute_slots) < needed:
        raise ValueError("Tree exploration requires scheduling capacity for its parallel branches")


def prepare(config, *, operators, **requirements):
    from corsi.kernel.runtime import operator_class

    config = normalize_config(config)
    selector = operators["select"]
    if not getattr(operator_class(selector), "multiple_parents", False):
        raise ValueError("Tree exploration requires a multi-parent Select operator")
    if selector["config"].get("count", 4) != config["parents_per_round"]:
        raise ValueError("Select count differs from parents_per_round")
    if not getattr(operator_class(operators["diagnose"]), "joint_parents", False):
        raise ValueError("Tree exploration requires one joint multi-parent Diagnose operator")
    return config, {}, False


def implementation_identity():
    import hashlib
    from pathlib import Path

    return {"controller": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}


class Orchestrator:
    def recover(self, ctx):
        # Stable per-slot keys and round plans replace the serial recovery policy.
        pass

    def run(self, ctx):
        runtime, history = ctx.runtime, []
        baseline = runtime.evaluate("baseline", ctx.root, "val")
        if not baseline["complete"]:
            return runtime.finish("baseline_failed", [])
        start, inherited = runtime.import_round("tree_exploration")
        if inherited is not None:
            history = list(inherited["history"])
        for index in runtime.rounds("tree_exploration", start):
            stop = runtime.stop_reason()
            if stop and runtime.load_record(f"evolution-round:round-{index}:commit") is None:
                break
            try:
                result = self.round(runtime, index, history, dict(ctx.config))
            except BudgetExhausted as exc:
                stop = str(exc)
                break
            except FAILURES as exc:
                control = f"attempt-{index}-selection"
                if runtime.terminal(control) is None:
                    runtime.fail(control, str(exc))
                stop = "round_failed"
                break
            for attempt in result["attempts"]:
                event = runtime.terminal(attempt)
                runtime.record_experience(event)
                history.append(
                    AttemptSummary(
                        attempt,
                        event.get("parent", {}).get("snapshot_id"),
                        event.get("candidate", {}).get("snapshot_id"),
                        AttemptStatus(event["status"]),
                        event["reason"],
                    )
                )
            plan = runtime.load_record(f"round-{index}:plan")
            frontier = list(dict.fromkeys(plan["versions"] + result["retained"]))
            runtime.commit_round(
                "tree_exploration",
                index,
                dict(versions=frontier, current=result["selected"], history=history),
                frontier,
            )
        else:
            stop = runtime.stop_reason() or "attempt_limit"
        state = runtime.version_state()
        return runtime.finish_selected(stop, state["population"], state["selected_version"] or ctx.root)

    def round(self, runtime, index, history, config):
        key = f"round-{index}"
        commit = runtime.load_record(f"evolution-round:{key}:commit")
        if commit is not None:
            return commit
        plan = runtime.load_record(f"{key}:plan")
        if plan is None:
            eligible = runtime.version_state()["population"]
            plan = runtime.record(
                f"{key}:plan",
                dict(
                    versions=eligible,
                    version_summaries=[asdict(v) for v in runtime.versions(eligible)],
                    tree=runtime.evolution_tree(),
                    count=config["parents_per_round"],
                ),
            )
        selection_attempt = f"attempt-{index}-selection"
        runtime.start(selection_attempt, control=True)
        context = runtime.context(selection_attempt)
        choice = runtime.call(
            runtime.operators.select,
            key=f"{selection_attempt}:select",
            stage_input=dict(
                attempt=selection_attempt,
                versions=tuple(VersionSummary(**v) for v in plan["version_summaries"]),
                history=tuple(history),
                parent_count=plan["count"],
                ctx=context,
                inputs=dict(evolution_tree=plan["tree"]),
            ),
        )
        runtime.finish_attempt(
            selection_attempt,
            "no_change",
            "Parent selection completed",
            parent=choice.parent_ids[0],
        )
        attempts = [f"attempt-{index}-branch-{slot}" for slot in range(plan["count"])]
        rows = []
        for slot, (attempt, parent) in enumerate(zip(attempts, choice.parent_ids, strict=True)):
            runtime.start(attempt, parent=parent, evolution_round=key)
            runtime.record(
                f"{attempt}:batch",
                dict(batch_id=key, slot=slot, selection_reason=choice.reasons[slot], parent_snapshot_id=parent),
            )
            ctx = replace(
                runtime.context(attempt),
                inputs=dict(
                    evolution_tree=plan["tree"],
                    branch_slot=slot,
                    parent_reason=choice.reasons[slot],
                    selected_parents=list(choice.parent_ids),
                ),
            )
            rows.append(dict(attempt=attempt, parent=parent, ctx=ctx))

        def phase(stage, inputs):
            results = runtime.map(
                getattr(runtime.operators, stage),
                inputs=inputs,
                keys=[f"{row['attempt']}:{stage}" for row in rows],
                batch_key=f"{key}:{stage}",
                max_concurrency=config["optimization_workers"],
            )
            kept = []
            for row, result in zip(rows, results, strict=True):
                if result.failed:
                    if runtime.terminal(row["attempt"]) is None:
                        runtime.fail(row["attempt"], str(result.error))
                else:
                    row[stage] = result.value
                    kept.append(row)
            return kept

        rows = phase(
            "rollout",
            [dict(runtime.rollout_input(r["attempt"], r["parent"], r["ctx"]), defer_evaluation=True) for r in rows],
        )
        ready = rows if len(rows) == plan["count"] else []
        pending = [r for r in ready if r["rollout"].reuse_result_id is None]
        train_requests = [
            dict(
                evaluation_id=f"{r['attempt']}:train",
                snapshot_id=r["parent"],
                split="train",
                attempt=r["attempt"],
                task_ids=r["rollout"].task_ids,
            )
            for r in pending
        ]
        train_reports = (
            runtime.evaluate_many(train_requests, parallelism=config["optimization_workers"]) if train_requests else []
        )
        by_attempt = {r["attempt"]: v for r, v in zip(pending, train_reports, strict=True)}
        for row in ready:
            plan_value = row["rollout"]
            report = (
                runtime.evaluation_report(plan_value.reuse_result_id)
                if plan_value.reuse_result_id
                else by_attempt.get(row["attempt"])
            )
            validate_train_feedback(report, parent_id=row["parent"], conditions=report["conditions"])
            row["rollout"] = report
        if len(rows) != plan["count"]:
            for row in rows:
                runtime.fail(row["attempt"], "Joint diagnosis requires feedback from every selected parent")
            rows = []
        elif rows:
            diagnosis_attempt = f"attempt-{index}-diagnosis"
            anchor = rows[0]
            branches = [
                dict(
                    branch_slot=r["ctx"].inputs["branch_slot"],
                    parent=r["parent"],
                    selection_reason=r["ctx"].inputs["parent_reason"],
                    report=r["rollout"],
                )
                for r in rows
            ]
            try:
                joint_plan, diagnosis_call = self.joint_diagnosis(
                    runtime, diagnosis_attempt, key, anchor, branches, plan, choice
                )
                by_slot = {r["branch_slot"]: r for r in joint_plan["directions"]}
                for row in rows:
                    direction = by_slot.get(row["ctx"].inputs["branch_slot"])
                    if direction is None:
                        raise KeyError(row["ctx"].inputs["branch_slot"])
                    text = (
                        joint_plan["comparison"]
                        + "\n\nDirection: "
                        + direction["direction"]
                        + "\nRationale: "
                        + direction["rationale"]
                        + "\nVerification plan: "
                        + direction["verification_plan"]
                    )
                    row["diagnose"] = DiagnosisReport(row["parent"], text)
                    runtime.record_result(row["attempt"], "diagnose", row["diagnose"])
                    runtime.record(
                        f"{row['attempt']}:diagnosis-source",
                        dict(
                            call_key=diagnosis_call,
                            branch_slot=direction["branch_slot"],
                            parent_snapshot_id=row["parent"],
                            plan_format=joint_plan["format"],
                        ),
                    )
                    row["ctx"] = replace(
                        row["ctx"],
                        inputs=dict(
                            row["ctx"].inputs,
                            joint_comparison=joint_plan["comparison"],
                            joint_directions=joint_plan["directions"],
                        ),
                    )
            except FAILURES as exc:
                for row in rows:
                    runtime.fail(row["attempt"], "Joint diagnosis failed: " + str(exc))
                rows = []
        rows = phase("optimize", [dict(r, diagnosis=r["diagnose"], history=tuple(history)) for r in rows])
        changed = []
        for row in rows:
            candidate = row["optimize"]["snapshot_id"]
            if candidate is None and "benchmark_tool_artifacts" not in row["optimize"]:
                runtime.finish_attempt(row["attempt"], "no_change", "No actual diff", parent=row["parent"])
                continue
            if candidate is not None:
                runtime.record_candidate(row["attempt"], row["parent"], row["optimize"], row["rollout"])
            row["candidate"] = candidate
            changed.append(row)
        rows = changed
        rows = phase(
            "filter",
            [dict(r, mutation=r["optimize"], report=r["rollout"], history=tuple(history)) for r in rows],
        )
        valid = []
        for row in rows:
            if row["filter"].accepted:
                if row["candidate"] is None:
                    runtime.finish_attempt(row["attempt"], "no_change", "No actual diff", parent=row["parent"])
                else:
                    valid.append(row)
            else:
                runtime.finish_attempt(
                    row["attempt"],
                    "rejected_filter",
                    row["filter"].reason,
                    parent=row["parent"],
                    candidate=row["candidate"],
                )
        rows = valid
        # All implementations and Filters finish before any formal candidate score.
        requests = []
        for row in rows:
            requests.extend(
                [
                    dict(
                        evaluation_id=f"{row['attempt']}:parent-val",
                        snapshot_id=row["parent"],
                        split="val",
                        attempt=row["attempt"],
                        dispatch_group=row["attempt"],
                    ),
                    dict(
                        evaluation_id=f"{row['attempt']}:candidate-val",
                        snapshot_id=row["candidate"],
                        split="val",
                        attempt=row["attempt"],
                        dispatch_group=row["attempt"],
                    ),
                ]
            )
        reports = runtime.evaluate_many(requests, parallelism=config["evaluation_workers"]) if requests else []
        entries = []
        for index, row in enumerate(rows):
            try:
                from corsi.contracts.validation import validate_gate_inputs

                parent, child = reports[2 * index:2 * index + 2]
                validate_gate_inputs(
                    child,
                    parent,
                    candidate_id=row["candidate"],
                    parent_id=row["parent"],
                    conditions=baseline_conditions(runtime),
                )
                decision = runtime.call(
                    runtime.operators.gate,
                    key=f"{row['attempt']}:gate",
                    stage_input=dict(row, parent_report=parent, child_report=child),
                )
                entries.append(
                    dict(
                        attempt=row["attempt"],
                        parent=row["parent"],
                        candidate=row["candidate"],
                        decision=decision,
                        reports=(parent, child),
                    )
                )
            except FAILURES as exc:
                runtime.fail(row["attempt"], str(exc))
        frontier = list(dict.fromkeys(plan["versions"] + [r["candidate"] for r in entries if r["decision"].accepted]))
        selected = best_version(runtime.versions(frontier), context.config["direction"]).snapshot_id
        return runtime.commit_evolution_round(key, entries, attempts=attempts, selected=selected)

    @staticmethod
    def joint_diagnosis(runtime, base, round_id, anchor, branches, plan, choice):
        feedback = None
        revision = 0
        while True:
            attempt = base if revision == 0 else base + "-repair-1"
            call_key = attempt + ":diagnose"
            runtime.start(attempt, parent=anchor["parent"], control=True, evolution_round=round_id)
            inputs = dict(evolution_tree=plan["tree"], selected_parents=list(choice.parent_ids))
            if feedback is not None:
                inputs["diagnosis_repair"] = feedback
            try:
                joint = runtime.call(
                    runtime.operators.diagnose,
                    key=call_key,
                    stage_input=dict(
                        attempt=attempt,
                        parent=anchor["parent"],
                        report=anchor["rollout"],
                        ctx=replace(runtime.context(attempt), inputs=inputs),
                        joint_branches=branches,
                    ),
                )
                result = validate_joint_diagnosis(joint, branches)
                runtime.finish_attempt(attempt, "no_change", "Joint diagnosis completed", parent=anchor["parent"])
                return result, call_key
            except InvalidOperatorOutput as exc:
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, str(exc))
                if revision:
                    raise
                saved = runtime.load_record(round_id + ":diagnosis-repair-feedback")
                if saved is None:
                    delivery = runtime.artifact(call_key, "joint-diagnosis-delivery", allow_rejected=True)
                    if delivery is None:
                        # No completed Agent delivery: this is not a repairable rejection.
                        raise exc
                    text = delivery.get("text", "")
                    saved = runtime.record(
                        round_id + ":diagnosis-repair-feedback",
                        dict(
                            validation_error=str(exc),
                            previous_delivery=text[:32000],
                            truncated=len(text) > 32000,
                            instruction=(
                                "Repair the ENTIRE joint-diagnosis-v1 JSON once. Fix the "
                                "validation error; "
                                "preserve assigned parents and cover every slot. Do not "
                                "implement source."
                            ),
                        ),
                    )
                feedback = saved
                revision += 1
            except FAILURES as exc:
                if runtime.terminal(attempt) is None:
                    runtime.fail(attempt, str(exc))
                raise


def baseline_conditions(runtime):
    return runtime.evaluation_report("baseline")["conditions"]
