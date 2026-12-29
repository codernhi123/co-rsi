# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RRSI rounds using the public orchestration runtime and managed operators."""

import copy
import importlib
import json
import math
import statistics

from corsi.algorithm.rrsi.config import normalize_config, normalize_search
from corsi.algorithm.rrsi.operators._rrsi import (
    REJECTION_REASON_LIMIT,
    directives,
    judge,
    measurement,
    validate_edits,
)
from corsi.contracts.models import (
    AttemptStatus,
    AttemptSummary,
    DiagnoseInput,
    FilterInput,
    GateInput,
    RolloutInput,
    SelectInput,
    Stage,
)
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.dispatch.worker import ExecutionFailed, encode
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.snapshot_store import ScopeViolation


def prepare(config, *, operators, **requirements):
    config = normalize_config(config)
    for stage, protocol in (
        ("optimize", "corsi.rrsi.proposal.v1"),
        ("filter", "corsi.rrsi.screen.v1"),
    ):
        spec = operators[stage]
        cls = importlib.import_module(spec["module"])
        for part in spec["name"].split("."):
            cls = getattr(cls, part)
        if getattr(cls, "rrsi_evidence", None) != protocol:
            raise ValueError(f"RRSI requires a {stage} operator declaring {protocol}")
    return config, dict(search=config), False


def _artifact(runtime, attempt, stage, name):
    value = runtime.artifact(f"{attempt}:{stage}", name, max_bytes=262144)
    if value is None:
        raise InvalidOperatorOutput(f"Missing committed {stage} evidence: {name}")
    return value


def _record_experience(runtime, decision):
    if not runtime.config.get("experience"):
        return
    plan = runtime.load_record(f"rrsi:round-{decision['round']}:plan")
    if plan is None or plan["incumbent_id"] != decision["parent_id"]:
        raise InvalidEvaluationResult("RRSI experience requires its frozen round plan")
    for entry in decision["outcomes"]:
        event = runtime.terminal(entry["attempt_id"])
        if event is not None:
            runtime.record_experience(event, parent_val_evaluation=plan["incumbent_evaluation"], respect_run_stop=True)


def _project(runtime, decision):
    plan = runtime.load_record(f"rrsi:round-{decision['round']}:plan")
    for entry in decision["outcomes"]:
        attempt = entry["attempt_id"]
        if runtime.terminal(attempt) is not None:
            continue
        result = dict(entry["result"])
        if result["status"] == "promoted" and attempt != decision["winner_attempt"]:
            result.update(
                status="rejected_gate",
                reason=json.dumps(
                    dict(
                        reason="round_rank_not_selected",
                        admissible=True,
                        winner_attempt=decision["winner_attempt"],
                    ),
                    sort_keys=True,
                ),
            )
        if result["status"] == "promoted":
            parent_report = runtime.evaluation_report(plan["incumbent_evaluation"])
            child_report = runtime.evaluation_report(entry["evaluation_id"])
            runtime.conclude_gate(
                attempt,
                result["parent"],
                result["candidate"],
                runtime.result(f"{attempt}:gate"),
                (parent_report, child_report),
                accept=True,
            )
        else:
            runtime.finish_attempt(attempt, **result)
        runtime.checkpoint("rrsi:terminal:committed")
    _record_experience(runtime, decision)


def _history(runtime, decisions):
    attempts, edits = [], []
    for decision in decisions:
        for entry in decision["outcomes"]:
            event = runtime.terminal(entry["attempt_id"])
            attempts.append(
                AttemptSummary(
                    entry["attempt_id"],
                    event.get("parent", {}).get("snapshot_id"),
                    event.get("candidate", {}).get("snapshot_id"),
                    AttemptStatus(event["status"]),
                    event["status"],
                    Stage(event["stage"]) if "stage" in event else None,
                )
            )
            measured = entry.get("measurement")
            parent = decision["parent_measurement"]
            for edit in entry.get("edits", []):
                summary = dict(
                    round=decision["round"],
                    attempt_id=entry["attempt_id"],
                    component=edit["component"],
                    hypothesis=edit["hypothesis"],
                    path=edit["operation"]["path"],
                    delta_score=measured["score"] - parent["score"] if measured else None,
                    delta_cost=(measured["cost"] - parent["cost"]) / parent["cost"] if measured else None,
                    won=entry["attempt_id"] == decision["winner_attempt"],
                    outcome=event["status"],
                )
                if "rejection" in entry:
                    summary["rejection"] = copy.deepcopy(entry["rejection"])
                edits.append(summary)
    return tuple(attempts), edits


def _rejected_edits(runtime, attempt, parent_id, candidate_id, feedback):
    proposal = _artifact(runtime, attempt, "optimize", "mutation-metadata")
    screen = _artifact(runtime, attempt, "filter", "filter-metadata")
    if not isinstance(proposal, dict) or set(proposal) != {"schema", "parent_id", "edits"}:
        raise InvalidOperatorOutput("Rejected proposal evidence identity mismatch")
    if proposal["schema"] != "corsi.rrsi.proposal.v1" or proposal["parent_id"] != parent_id:
        raise InvalidOperatorOutput("Rejected proposal evidence identity mismatch")
    screen_error = "Rejected screening evidence identity or content mismatch"
    if not isinstance(screen, dict) or screen.get("schema") != "corsi.rrsi.screen.v1":
        raise InvalidOperatorOutput(screen_error)
    if screen.get("parent_id") != parent_id or screen.get("candidate_id") != candidate_id:
        raise InvalidOperatorOutput(screen_error)
    if screen.get("accepted") is not False or screen.get("components") != []:
        raise InvalidOperatorOutput(screen_error)
    reason = screen.get("reason")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > REJECTION_REASON_LIMIT:
        raise InvalidOperatorOutput(screen_error)
    if not isinstance(screen.get("reason_truncated"), bool):
        raise InvalidOperatorOutput(screen_error)
    edits = validate_edits(proposal["edits"], feedback)
    if not edits:
        raise InvalidOperatorOutput("Rejected candidate requires declared edits")
    return edits, dict(stage="filter", reason=screen["reason"], reason_truncated=screen["reason_truncated"])


def _attempt(runtime, attempt, incumbent, history, context, parent_evaluation):
    choice = runtime.compute(
        f"{attempt}:select",
        runtime.operator_spec("select"),
        request=SelectInput(versions=runtime.versions([incumbent]), history=history),
        slot="select",
        role="select",
        config_override=context,
    )
    parent = choice.parent_id
    plan = runtime.compute(
        f"{attempt}:rollout:plan",
        runtime.operator_spec("rollout"),
        request=RolloutInput(parent_id=parent),
        slot="rollout",
        role="rollout",
        config_override=context,
    )
    report = runtime.rollout(f"{attempt}:train", parent, plan=plan, attempt=attempt).report
    diagnosis = runtime.compute(
        f"{attempt}:diagnose",
        runtime.operator_spec("diagnose"),
        request=DiagnoseInput(parent=runtime.view(parent), rollout=report),
        slot="diagnose",
        role="diagnose",
        config_override=context,
    )
    new_snap, receipt = runtime.edit(
        f"{attempt}:optimize",
        parent,
        runtime.operator_spec("optimize"),
        request=diagnosis,
        origin_parent_id=parent,
        slot="optimize",
        config_override=context,
    )
    candidate = new_snap.snapshot_id
    if candidate == parent and not receipt.tool_artifacts:
        runtime.finish_attempt(attempt, "no_change", "No actual diff", parent=parent)
        return None
    diff_obj = runtime.state.diff(candidate, against=parent)
    mutation = dict(snapshot_id=candidate, diff=encode(diff_obj.files))
    runtime.record_candidate(attempt, parent, mutation, report)
    guard_config = dict(
        context,
        mutation_metadata=json.dumps(
            _artifact(runtime, attempt, "optimize", "mutation-metadata"),
            allow_nan=False,
            sort_keys=True,
        ),
    )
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
        config_override=guard_config,
    )
    if not check.accepted:
        runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
        return None
    parent_report = runtime.evaluation_report(parent_evaluation)
    if parent_report["snapshot_id"] != parent or parent_report["split"] != "val":
        raise InvalidEvaluationResult("Parent evaluation is not the frozen incumbent measurement")
    child_report, parent_report = runtime.gate_reports(attempt, parent, candidate, parent_report=parent_report)
    gate_config = dict(
        context,
        filter_metadata=json.dumps(
            _artifact(runtime, attempt, "filter", "filter-metadata"),
            allow_nan=False,
            sort_keys=True,
        ),
    )
    decision = runtime.compute(
        f"{attempt}:gate",
        runtime.operator_spec("gate"),
        request=GateInput(candidate_val=child_report, parent_val=parent_report),
        target_snapshot_id=candidate,
        slot="gate",
        role="gate",
        config_override=gate_config,
    )
    return dict(
        status="promoted" if decision.accepted else "rejected_gate",
        reason=decision.reason,
        parent=parent,
        candidate=candidate,
        evaluation_refs=runtime.evaluation_refs((parent_report, child_report)),
    )


class RRSIOrchestrator:
    @staticmethod
    def recover(ctx):
        runtime = ctx.runtime
        normalize_search(dict(ctx.config), runtime.max_attempts)
        for index in range(runtime.max_attempts):
            decision = runtime.load_record(f"rrsi:round-{index}:decision")
            if decision is not None:
                _record_experience(runtime, decision)

    @staticmethod
    def run(ctx):
        runtime = ctx.runtime
        config = normalize_search(dict(ctx.config), runtime.max_attempts)
        if runtime.config["primary_metric"] is None:
            raise ValueError("RRSI requires a declared primary metric")
        baseline = runtime.evaluate("baseline", ctx.root, "val")
        if not baseline["complete"]:
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        return run_rrsi(runtime, ctx.root, baseline, config)


def run_rrsi(runtime, root, baseline, config):
    metric = runtime.config["primary_metric"]
    direction = baseline["conditions"]["metrics"][metric]["direction"]
    incumbent, incumbent_report = root, "baseline"
    current = measurement(baseline, config, metric, direction)
    if current["cost"] <= 0:
        raise InvalidEvaluationResult("RRSI needs a positive measured baseline cost")
    best, best_version = current["score"], incumbent
    versions, decisions, trajectory = [incumbent], [], [best]
    start, state = runtime.import_round("rrsi")
    calibration = runtime.load_record("rrsi:calibration")
    prior_history, prior_edits = (), []
    attempt_index = 0
    if state:
        incumbent, incumbent_report, current = (
            state["current"],
            state["report"],
            state["measurement"],
        )
        best, best_version = state["best_score"], state["best_version"]
        versions, trajectory = state["versions"], state["trajectory"]
        prior_history, prior_edits = tuple(state["history"]), state["edits"]
        calibration, attempt_index = state["calibration"], state["next_attempt"]

    def finish(reason):
        return runtime.finish_selected(
            reason,
            versions,
            incumbent,
            selected_evaluation=incumbent_report,
            search=dict(
                algorithm="rrsi",
                completed_rounds=start + len(decisions),
                incumbent_id=incumbent,
                incumbent_measurement=current,
                best_score=best,
                best_version=best_version,
                calibration=calibration,
                trajectory=trajectory,
            ),
        )

    if calibration is None:
        if config["noise_band"] is not None:
            calibration = dict(
                delta=config["noise_band"],
                method="declared",
                note=config["noise_note"],
                evaluation_ids=["baseline"],
            )
        else:
            scores, refs = [current["score"]], ["baseline"]
            for index in range(1, config["calibration_repeats"]):
                stop = runtime.stop_reason()
                if stop:
                    return finish(stop)
                eid = f"rrsi:calibration-{index}"
                report = runtime.evaluate(eid, root, "val")
                # A complete final grade can consume the remaining budget and still count.
                if not report["complete"]:
                    stop = runtime.stop_reason()
                    if stop:
                        return finish(stop)
                if report["conditions"] != baseline["conditions"]:
                    raise InvalidEvaluationResult("Noise calibration conditions changed")
                scores.append(measurement(report, config, metric, direction)["score"])
                refs.append(eid)
            calibration = dict(
                delta=config["calibration_z"] * math.sqrt(2) * statistics.stdev(scores),
                method="repeated_base_evaluations",
                scores=scores,
                z=config["calibration_z"],
                evaluation_ids=refs,
            )
        runtime.record("rrsi:calibration", calibration)
    delta = calibration["delta"]
    count = config["candidates_per_round"]
    rounds = runtime.max_attempts
    for t in runtime.rounds("rrsi", start):
        rounds = runtime.max_attempts
        decision_key = f"rrsi:round-{t}:decision"
        saved = runtime.load_record(decision_key)
        if saved is None:
            if runtime.stop_reason():
                return finish(runtime.stop_reason())
            history, edits = _history(runtime, decisions)
            history = prior_history + history
            feedback = directives(t, rounds, trajectory, prior_edits + edits, delta, config)
            feedback.update(incumbent=current, best_score=best, delta=delta)
            plan = runtime.record(
                f"rrsi:round-{t}:plan",
                dict(
                    round=t,
                    incumbent_id=incumbent,
                    incumbent_evaluation=incumbent_report,
                    parent_measurement=current,
                    best_score=best,
                    feedback=feedback,
                    experiences=(),
                ),
            )
            outcomes = []
            for slot in range(count):
                attempt = f"attempt-{attempt_index + slot}"
                key = f"rrsi:{attempt}:outcome"
                entry = runtime.load_record(key)
                if entry is None:
                    if runtime.stop_reason():
                        return finish(runtime.stop_reason())
                    details = copy.deepcopy(plan["feedback"])
                    details["candidate_slot"] = slot
                    details["reserved_exploration"] = bool(
                        details["stalled"] and details["untried"] and slot >= count - config["exploration_slots"]
                    )
                    state = dict(
                        config=config,
                        incumbent_id=incumbent,
                        best_score=best,
                        delta=delta,
                        winning_components=details["winning_components"],
                    )
                    context = dict(
                        rrsi_feedback=json.dumps(details, allow_nan=False, sort_keys=True),
                        rrsi_state=json.dumps(state, allow_nan=False, sort_keys=True),
                    )
                    runtime.start(attempt, round_number=t + 1)
                    try:
                        result = _attempt(runtime, attempt, incumbent, history, context, incumbent_report)
                    except BudgetExhausted as exc:
                        return finish(str(exc))
                    except (
                        ExecutionFailed,
                        InvalidOperatorOutput,
                        InvalidEvaluationResult,
                        ScopeViolation,
                    ) as exc:
                        runtime.fail(attempt, str(exc))
                        result = None
                    if result is None:
                        terminal = runtime.terminal(attempt)
                        result = {k: terminal[k] for k in ("status", "reason")}
                        for role in ("parent", "candidate"):
                            if role in terminal:
                                result[role] = terminal[role]["snapshot_id"]
                        entry = dict(attempt_id=attempt, result=result, edits=[])
                        if result["status"] == "rejected_filter":
                            entry["edits"], entry["rejection"] = _rejected_edits(
                                runtime, attempt, result["parent"], result["candidate"], details
                            )
                    else:
                        eid = f"{attempt}:candidate-val"
                        measured = measurement(runtime.evaluation_report(eid), config, metric, direction)
                        proposal = _artifact(runtime, attempt, "optimize", "mutation-metadata")
                        screen = _artifact(runtime, attempt, "filter", "filter-metadata")
                        novelty = len(
                            (set(screen["components"]) & set(config["structural_components"]))
                            - set(details["winning_components"])
                        )
                        admission = judge(measured, current, best, delta, novelty, config)
                        if not admission["accepted"]:
                            result.update(status="rejected_gate", reason=json.dumps(admission, sort_keys=True))
                        entry = dict(
                            attempt_id=attempt,
                            result=result,
                            measurement=measured,
                            evaluation_id=eid,
                            edits=proposal["edits"],
                        )
                    runtime.record(key, entry)
                    runtime.checkpoint("rrsi:candidate:saved")
                outcomes.append(entry)
            if runtime.stop_reason():
                return finish(runtime.stop_reason())
            eligible = [e for e in outcomes if e["result"]["status"] == "promoted"]
            winner = max(eligible, key=lambda e: e["measurement"]["score"]) if eligible else None
            saved = dict(
                round=t,
                parent_id=incumbent,
                parent_measurement=current,
                outcomes=outcomes,
                winner_attempt=winner["attempt_id"] if winner else None,
                incumbent_id=winner["result"]["candidate"] if winner else incumbent,
                incumbent_evaluation=winner["evaluation_id"] if winner else incumbent_report,
                incumbent_measurement=winner["measurement"] if winner else current,
            )
            runtime.record(decision_key, saved)
            runtime.checkpoint("rrsi:round:saved")
        _project(runtime, saved)
        runtime.checkpoint("rrsi:round:projected")
        incumbent, incumbent_report, current = (
            saved["incumbent_id"],
            saved["incumbent_evaluation"],
            saved["incumbent_measurement"],
        )
        if saved["winner_attempt"] is not None:
            versions.append(incumbent)
        if current["score"] > best:
            best, best_version = current["score"], incumbent
        trajectory.append(current["score"])
        decisions.append(saved)
        attempt_index += count
        history, edits = _history(runtime, decisions)
        runtime.commit_round(
            "rrsi",
            t,
            dict(
                current=incumbent,
                report=incumbent_report,
                measurement=current,
                best_score=best,
                best_version=best_version,
                versions=versions,
                trajectory=trajectory,
                history=prior_history + history,
                edits=prior_edits + edits,
                calibration=calibration,
                next_attempt=attempt_index,
            ),
            versions,
        )
    return finish(runtime.stop_reason() or "attempt_limit")


Orchestrator = RRSIOrchestrator
