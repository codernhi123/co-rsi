# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Six-stage multi-parent exploration with a durable, atomic round frontier."""

from corsi.contracts.models import (
    AttemptStatus,
    AttemptSummary,
    DiagnoseInput,
    DiagnosisReport,
    EditTask,
    FilterInput,
    GateInput,
    OpSpec,
    RolloutInput,
    SelectInput,
    VersionSummary,
    to_plain_data,
)
from corsi.contracts.validation import (
    InvalidOperatorOutput,
    validate_joint_diagnosis,
    validate_train_feedback,
)
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.operator.select.greedy_best import best_version
from corsi.orchestration.search.queries import compact_joint_branch_views
from corsi.substrate.configuration import fields, integer
from corsi.substrate.metering.llm_meter import BudgetExhausted


def _unpack_edit_result(value, parent: str):
    snap_or_id, receipt = value
    snap_id = snap_or_id.snapshot_id if hasattr(snap_or_id, "snapshot_id") else snap_or_id
    candidate = snap_id if snap_id != parent else None
    tool_artifacts = tuple(getattr(receipt, "tool_artifacts", ()) or ())
    return candidate, tool_artifacts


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
    @staticmethod
    def recover(ctx):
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
                    version_summaries=[to_plain_data(v) for v in runtime.versions(eligible)],
                    tree=runtime.evolution_tree(),
                    count=config["parents_per_round"],
                ),
            )
        selection_attempt = f"attempt-{index}-selection"
        runtime.start(selection_attempt, control=True)
        context = runtime.context(selection_attempt)
        choice = runtime.compute(
            f"{selection_attempt}:select",
            runtime.operator_spec("select"),
            request=SelectInput(
                versions=tuple(VersionSummary(**v) for v in plan["version_summaries"]),
                history=tuple(history),
                parent_count=plan["count"],
                evolution_tree=plan["tree"],
            ),
            slot="select",
            role="select",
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
            rows.append(
                dict(
                    attempt=attempt,
                    parent=parent,
                    ctx=runtime.context(attempt),
                    evolution_tree=plan["tree"],
                    branch_slot=slot,
                    parent_reason=choice.reasons[slot],
                    selected_parents=tuple(choice.parent_ids),
                )
            )

        def phase(stage, specs):
            results = runtime.map_ops(
                f"{key}:{stage}",
                specs,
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

        rollout_spec = runtime.operator_spec("rollout")
        rollout_specs = []
        for r in rows:
            rollout_in = runtime.rollout_input(r["attempt"], r["parent"], r["ctx"])
            rollout_specs.append(
                OpSpec(
                    key=f"{r['attempt']}:rollout",
                    operator=rollout_spec,
                    request=RolloutInput(
                        parent_id=r["parent"],
                        tasks=rollout_in["tasks"],
                        cached_results=rollout_in["cached"],
                    ),
                    slot="rollout",
                    role="rollout",
                )
            )
        rows = phase("rollout", rollout_specs)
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
                    branch_slot=r["branch_slot"],
                    parent=r["parent"],
                    selection_reason=r["parent_reason"],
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
                    direction = by_slot.get(row["branch_slot"])
                    if direction is None:
                        raise KeyError(row["branch_slot"])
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
                    row["joint_comparison"] = joint_plan["comparison"]
                    row["joint_directions"] = joint_plan["directions"]
            except FAILURES as exc:
                for row in rows:
                    runtime.fail(row["attempt"], "Joint diagnosis failed: " + str(exc))
                rows = []
        opt_spec = runtime.operator_spec("optimize")
        rows = phase(
            "optimize",
            [
                OpSpec(
                    key=f"{r['attempt']}:optimize",
                    operator=opt_spec,
                    request=EditTask(
                        instruction=r["diagnose"].summary,
                        evolution_tree=r["evolution_tree"],
                        stage_notes=dict(
                            branch_slot=r["branch_slot"],
                            parent_reason=r["parent_reason"],
                            selected_parents=list(r["selected_parents"]),
                            joint_comparison=r.get("joint_comparison"),
                            joint_directions=r.get("joint_directions"),
                        ),
                    ),
                    base_snapshot_id=r["parent"],
                    origin_parent_id=r["parent"],
                    slot="optimize",
                )
                for r in rows
            ],
        )
        changed = []
        for row in rows:
            candidate, tool_artifacts = _unpack_edit_result(row["optimize"], row["parent"])
            if candidate is None and not tool_artifacts:
                runtime.finish_attempt(row["attempt"], "no_change", "No actual diff", parent=row["parent"])
                continue
            if candidate is not None:
                diff = runtime.state.diff(candidate, against=row["parent"])
                mutation = {"snapshot_id": candidate, "diff": encode(diff.files)}
                runtime.record_candidate(row["attempt"], row["parent"], mutation, row["rollout"])
                row["filter_diff"] = diff
            else:
                row["filter_diff"] = ()
            row["candidate"] = candidate
            row["tool_artifacts"] = tool_artifacts
            changed.append(row)
        rows = changed
        flt_spec = runtime.operator_spec("filter")
        flt_specs = []
        for r in rows:
            parent_view = runtime.view(r["parent"])
            cand_view = runtime.view(r["candidate"]) if r["candidate"] is not None else parent_view
            flt_specs.append(
                OpSpec(
                    key=f"{r['attempt']}:filter",
                    operator=flt_spec,
                    request=FilterInput(
                        parent=parent_view,
                        candidate=cand_view,
                        diff=r["filter_diff"],
                        rollout=r["rollout"],
                        tool_artifacts=tuple(r["tool_artifacts"] or ()),
                    ),
                    target_snapshot_id=r["candidate"],
                    slot="filter",
                    role="filter",
                )
            )
        rows = phase("filter", flt_specs)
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
                decision = runtime.compute(
                    f"{row['attempt']}:gate",
                    runtime.operator_spec("gate"),
                    request=GateInput(
                        candidate_val=child,
                        parent_val=parent,
                    ),
                    target_snapshot_id=row["candidate"],
                    slot="gate",
                    role="gate",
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
            try:
                branch_rows = [
                    dict(
                        branch_slot=row["branch_slot"],
                        parent=row["parent"],
                        selection_reason=row["selection_reason"],
                        feedback=operator_feedback(row["report"]),
                    )
                    for row in branches
                ]
                compact_branches, compact_views = compact_joint_branch_views(
                    runtime.state,
                    anchor["parent"],
                    branch_rows,
                )
                joint = runtime.compute(
                    call_key,
                    runtime.operator_spec("diagnose"),
                    request=DiagnoseInput(
                        parent=runtime.view(anchor["parent"]),
                        rollout=anchor["rollout"],
                        evolution_tree=plan["tree"],
                        selected_parents=tuple(choice.parent_ids),
                        joint_branches=tuple(compact_branches),
                        joint_parent_views=tuple(compact_views),
                        diagnosis_repair=feedback,
                        stage_notes={"joint_shared_context": True},
                    ),
                    slot="diagnose",
                    role="diagnose",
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
