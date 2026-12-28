# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Frozen-opponent group evolution using managed calls, task grading and role Gates."""

import hashlib
import json
import random

from corsi.contracts.benchmark import Task
from corsi.contracts.models import (
    AttemptStatus,
    AttemptSummary,
    DiagnosisReport,
    FilterInput,
    GateInput,
    OpSpec,
)
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.batching import FAILURES
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.showcase import managed_showcase
from corsi.orchestration.context import runtime_seed
from corsi.orchestration.operator._artifact_task import roles
from corsi.substrate.configuration import fields, integer
from corsi.substrate.metering.llm_meter import BudgetExhausted


def _unpack_edit_result(value, parent: str):
    snap_or_id, receipt = value
    snap_id = snap_or_id.snapshot_id if hasattr(snap_or_id, "snapshot_id") else snap_or_id
    candidate = snap_id if snap_id != parent else None
    tool_artifacts = tuple(getattr(receipt, "tool_artifacts", ()) or ())
    return candidate, tool_artifacts

configurable_operators = ("optimize", "filter", "gate")
RETIRES_ORCHESTRATOR_SEED = True


def normalize_config(config):
    defaults = dict(persistent_sessions=False) if "persistent_sessions" in config else {}
    value = fields(config, dict(num_agents=None, optimization_workers=6, rollout_workers=1,
                               seed=None, showcase=False,
                               evaluation_seed=None, report_train=False, **defaults))
    if not isinstance(value['report_train'], bool):
        raise ValueError('report_train must be boolean')
    if not value['report_train']:
        value.pop('report_train')
    if value['evaluation_seed'] is None:
        value.pop('evaluation_seed')  # Preserve existing frozen Recipe identities.
    else:
        integer(value['evaluation_seed'], 'evaluation_seed', 0)
    if not isinstance(value['showcase'], bool):
        raise ValueError('showcase must be boolean')
    if not value['showcase']:
        value.pop('showcase')  # Existing recipes keep their frozen identities.
    if not isinstance(value.get("persistent_sessions", False), bool):
        raise ValueError("persistent_sessions must be boolean")
    if value["num_agents"] is not None:
        integer(value["num_agents"], "num_agents", 2)
    integer(value["optimization_workers"], "optimization_workers", 1)
    integer(value["rollout_workers"], "rollout_workers", 1)
    if value["seed"] is not None:
        integer(value["seed"], "seed", 0)
    else:
        value.pop("seed", None)
    if value["rollout_workers"] == 1:
        value.pop("rollout_workers")  # Preserve existing serial Recipe identities.
    return value


def prepare(config, *, operators, **requirements):
    value = normalize_config(config)
    if value.get("persistent_sessions") and not (
        operators["optimize"]["config"].get("session") or {}
    ).get("enabled"):
        raise ValueError("Set optimize.config.session.enabled to enable persistent group sessions")
    return value, {}, None


def validate_loop(config, loop):
    from corsi.kernel.scheduling import resolve_scheduling_config

    resolved = resolve_scheduling_config(loop.get("scheduling"))
    required = max(
        config.get("rollout_workers", 1),
        min(config["optimization_workers"], config["num_agents"] or config["optimization_workers"]),
    )
    if min(resolved.search_frontier, resolved.compute_slots) < required:
        raise ValueError("Group scheduling capacity must cover rollout_workers and optimization_workers")


def _tasks(runtime, plan):
    """Task adapters receive the frozen plan; business rules stay in the task."""
    result = []
    for task in runtime.tasks:
        if task.split != "val":
            continue
        for seat, order in enumerate(plan["orders"]):
            group = dict(seed=plan["seed"], order=order, round=plan["round"])
            content = hashlib.sha256(json.dumps([task.content_id, group], sort_keys=True).encode()).hexdigest()
            result.append(
                Task(
                    task.task_id + "@seat-" + str(seat),
                    content,
                    "val",
                    dict(task.public_input, optimization_group=group),
                    seed=plan["seed"],
                )
            )
    if not result:
        raise ValueError("Group optimization requires task-owned Validation evaluations")
    return tuple(result)


def _complete(report):
    return report["complete"] and all(item["status"] == "graded" for item in report["items"])


class Orchestrator:
    @staticmethod
    def recover(ctx):
        # Round plans and runtime.map receipts are the recovery authority.
        # Do not run the default single-candidate recovery policy on group attempts.
        pass

    def run(self, ctx):
        runtime = ctx.runtime
        config = normalize_config(dict(ctx.config))
        entries = roles(runtime.view(ctx.root).files, config["num_agents"])
        names = [item["id"] for item in entries]
        parent, history, rounds = ctx.root, {name: [] for name in names}, []

        start, state = runtime.import_round("artifact_group")
        if state:
            parent, history, rounds = state["current"], state["role_history"], state["rounds"]
        try:
            if config.get("report_train"):
                runtime.evaluate("group-root:train", parent, "train")
            if config.get("showcase"):
                managed_showcase(runtime, parent, "group-root", names)
            for index in runtime.rounds("artifact_group", start):
                key = f"attempt-{index}-group"
                saved = runtime.load_record(key + ":finished")
                if saved is None:
                    stop = runtime.stop_reason()
                    if stop:
                        return runtime.finish_selected(stop, [parent], parent, group_rounds=rounds)
                    parent = self.round(
                        runtime,
                        key,
                        index,
                        parent,
                        entries,
                        history,
                        config,
                        previous=rounds[-1] if rounds else None,
                    )
                    saved = runtime.load_record(key + ":finished")
                else:
                    parent = saved["snapshot_id"]
                rounds.append(saved)
                if config.get("report_train"):
                    runtime.evaluate(key + ":train", parent, "train")
                if config.get("showcase"):
                    managed_showcase(runtime, parent, key, names)
                for role, attempt in zip(entries, saved["attempts"], strict=True):
                    event = runtime.terminal(attempt)
                    history[role["id"]].append(
                        AttemptSummary(
                            attempt,
                            event.get("parent", {}).get("snapshot_id"),
                            event.get("candidate", {}).get("snapshot_id"),
                            AttemptStatus(event["status"]),
                            event["status"],
                        )
                    )
                runtime.commit_round(
                    "artifact_group",
                    index,
                    dict(current=parent, role_history=history, rounds=rounds),
                    [parent],
                )
        except BudgetExhausted as exc:
            return runtime.finish_selected(str(exc), [parent], parent, group_rounds=rounds)
        return runtime.finish_selected(runtime.stop_reason() or "attempt_limit", [parent], parent, group_rounds=rounds)

    @staticmethod
    def round(runtime, key, index, parent, entries, history, config, *, previous):
        names = [role["id"] for role in entries]
        plan = runtime.load_record(key + ":plan")
        if plan is None:
            seed = config.get("evaluation_seed")
            if seed is None:
                payload = f"{runtime.planning_run_id}:{runtime_seed(runtime, config)}:{index}".encode()
                seed = (
                    int.from_bytes(
                        hashlib.sha256(payload).digest()[:4],
                        "big",
                    )
                    or 1
                )
            order = list(names)
            random.Random(seed).shuffle(order)
            plan = runtime.record(
                key + ":plan",
                dict(parent=parent, round=index, seed=seed, orders=[order[n:] + order[:n] for n in range(len(order))]),
            )
        if plan["parent"] != parent:
            raise ValueError("Frozen group parent identity changed")
        tasks = _tasks(runtime, plan)
        baseline_id = "baseline" if index == 0 else key + ":baseline"
        rollout_options = {"parallelism": config["rollout_workers"]} if config.get("rollout_workers", 1) > 1 else {}
        baseline = runtime.evaluate(baseline_id, parent, "val", tasks_override=tasks, **rollout_options)
        if not _complete(baseline):
            raise InvalidEvaluationResult("Frozen parent lineup failed task evaluation")
        attempts = [f"attempt-{index}-agent-{name}" for name in names]
        specs, spec_attempts, role_configs = [], [], {}
        opt_spec = runtime.operator_spec("optimize")
        flt_spec = runtime.operator_spec("filter")
        gate_spec = runtime.operator_spec("gate")
        parent_view = runtime.view(parent)
        for role, attempt in zip(entries, attempts, strict=True):
            runtime.start(attempt)
            role_cfg = dict(
                agent_id=role["id"],
                num_agents=len(entries),
                group_round=index,
                group_history=json.dumps(history[role["id"]], default=lambda x: x.__dict__),
            )
            role_configs[attempt] = role_cfg
            # Only committed public summaries are supplied, never private grading artifacts.
            diagnosis = DiagnosisReport(
                parent,
                json.dumps(dict(objective=role["objective"], previous_round=previous), ensure_ascii=False),
            )
            runtime.record_result(attempt, "diagnose", diagnosis)
            specs.append(
                OpSpec(
                    key=attempt + ":optimize",
                    operator=opt_spec,
                    request=diagnosis,
                    base_snapshot_id=parent,
                    origin_parent_id=parent,
                    slot="optimize",
                    config_override=role_cfg,
                )
            )
            spec_attempts.append(attempt)
        # map_ops uses the kernel's coordinator and durable primitive receipts, not Python threads.
        if specs:
            results = runtime.map_ops(
                key + ":proposals",
                specs,
                max_concurrency=min(config["optimization_workers"], len(entries)),
            )
            for attempt_id, result in zip(spec_attempts, results, strict=True):
                if result.failed and runtime.terminal(attempt_id) is None:
                    runtime.fail(attempt_id, str(result.error))
        runtime.checkpoint("group:all-proposals-recorded")

        def prepare_candidate(role, attempt):
            if runtime.terminal(attempt) is not None:
                return None
            try:
                candidate, tool_artifacts = _unpack_edit_result(runtime.result(attempt + ":optimize"), parent)
                if candidate is None and not tool_artifacts:
                    runtime.finish_attempt(attempt, "no_change", "No role change", parent=parent, group_tasks=tasks)
                    return None
                if candidate is not None:
                    runtime.validate_group_candidate(parent, candidate, role)
                    diff = runtime.state.diff(candidate, against=parent)
                    mutation = {"snapshot_id": candidate, "diff": encode(diff.files)}
                    runtime.record_candidate(attempt, parent, mutation, baseline)
                    cand_view = runtime.view(candidate)
                    filter_diff = diff
                else:
                    cand_view = parent_view
                    filter_diff = ()
                check = runtime.compute(
                    attempt + ":filter",
                    flt_spec,
                    request=FilterInput(
                        parent=parent_view,
                        candidate=cand_view,
                        diff=filter_diff,
                        rollout=baseline,
                        tool_artifacts=tuple(tool_artifacts or ()),
                    ),
                    target_snapshot_id=candidate,
                    slot="filter",
                    role="filter",
                    config_override={**role_configs[attempt], "group_validation": True},
                )
                if not check.accepted:
                    runtime.finish_attempt(attempt, "rejected_filter", check.reason, parent=parent, candidate=candidate)
                    return None
                if candidate is None:
                    runtime.finish_attempt(attempt, "no_change", "No role change", parent=parent, group_tasks=tasks)
                    return None
                return dict(attempt=attempt, candidate=candidate, role_cfg=role_configs[attempt])
            except FAILURES as exc:
                runtime.fail(attempt, str(exc))
                return None

        def conclude_candidate(row, child):
            attempt, candidate = row["attempt"], row["candidate"]
            try:
                if not _complete(child):
                    runtime.finish_attempt(
                        attempt,
                        "rejected_gate",
                        "Candidate task evaluation incomplete or invalid",
                        parent=parent,
                        candidate=candidate,
                    )
                else:
                    decision = runtime.compute(
                        attempt + ":gate",
                        gate_spec,
                        request=GateInput(
                            candidate_val=child,
                            parent_val=baseline,
                        ),
                        target_snapshot_id=candidate,
                        slot="gate",
                        role="gate",
                        config_override=row["role_cfg"],
                    )
                    runtime.conclude_group_gate(
                        attempt,
                        parent,
                        candidate,
                        decision,
                        (baseline, child),
                        accept=decision.accepted,
                        group_tasks=tasks,
                    )
            except FAILURES as exc:
                runtime.fail(attempt, str(exc))

        if config.get("rollout_workers", 1) > 1:
            pending = []
            for role, attempt in zip(entries, attempts, strict=True):
                row = prepare_candidate(role, attempt)
                if row is not None:
                    pending.append(row)
            requests = [
                dict(
                    evaluation_id=row["attempt"] + ":group-val",
                    snapshot_id=row["candidate"],
                    split="val",
                    attempt=row["attempt"],
                    tasks_override=tasks,
                )
                for row in pending
            ]
            reports = runtime.evaluate_many(requests, parallelism=config["rollout_workers"]) if requests else []
            runtime.checkpoint("group:candidate-evaluations-recorded")
            for row, child in zip(pending, reports, strict=True):
                conclude_candidate(row, child)
        else:
            # Preserve the original serial stage order when sharing is disabled.
            for role, attempt in zip(entries, attempts, strict=True):
                row = prepare_candidate(role, attempt)
                if row is not None:
                    try:
                        child = runtime.evaluate(
                            attempt + ":group-val",
                            row["candidate"],
                            "val",
                            attempt,
                            tasks_override=tasks,
                        )
                        conclude_candidate(row, child)
                    except FAILURES as exc:
                        runtime.fail(attempt, str(exc))
        decisions = {}
        for role, attempt in zip(entries, attempts, strict=True):
            event = runtime.terminal(attempt)
            decisions[role["id"]] = dict(
                attempt_id=attempt,
                status=event["status"],
                candidate=event.get("candidate", {}).get("snapshot_id"),
                reason=event.get("reason"),
                evaluation_refs=event.get("evaluation_refs", []),
            )
        selected = runtime.commit_group(key, parent, entries, attempts)
        runtime.record(
            key + ":finished",
            dict(
                round=index,
                parent=parent,
                snapshot_id=selected,
                seed=plan["seed"],
                orders=plan["orders"],
                attempts=attempts,
                decisions=decisions,
            ),
        )
        runtime.checkpoint("group:round-published")
        return selected
