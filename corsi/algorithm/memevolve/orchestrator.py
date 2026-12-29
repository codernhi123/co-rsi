# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline adaptation of https://github.com/bingreeky/MemEvolve at 6035d5659d7a092dbfa6a87b1a32a3cee652ba54."""

import json
from random import Random

from corsi.algorithm.memevolve.config import normalize_config, prepare, validate_loop, validate_scope
from corsi.algorithm.memevolve.policy import MEMORY, POLICY, objective, rank, valid_memory, valid_policy
from corsi.contracts.models import EditTask
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.evaluation.evaluator import operator_feedback
from corsi.orchestration.operator.shared.evidence import latest_public_task_evidence
from corsi.substrate.metering.llm_meter import BudgetExhausted

__all__ = ["Orchestrator", "normalize_config", "prepare", "validate_loop", "validate_scope"]
configurable_operators = ("optimize",)


def _rank_reports(reports, metric):
    objectives = {}
    for key, report in reports.items():
        value = objective(report, metric)
        if value is not None:
            objectives[key] = value
    return rank(objectives)


def _round(runtime, config, index, state, batch, final_batch):
    parent = state.get("current")
    prefix = f"memevolve:{index}"
    metric = runtime.config.get("primary_metric")
    source = runtime.evaluate(f"{prefix}:feedback", parent, "train", task_ids=batch)
    if not source.get("complete"):
        return None
    public = {task.task_id: task.public_input for task in runtime.tasks if task.task_id in batch}
    train = latest_public_task_evidence(operator_feedback(source).get("items"), public)
    snapshots = {"parent": parent}
    for slot in range(config.get("candidates")):
        attempt = f"attempt-{index * config.get('candidates') + slot}"
        runtime.start(attempt, parent=parent, evolution_round=index)
        new_snap, receipt = runtime.edit(
            f"{attempt}:optimize",
            parent,
            runtime.operator_spec("optimize"),
            request=EditTask(focus_paths=(MEMORY, POLICY), stage_notes=dict(slot=slot, train=train)),
            origin_parent_id=parent,
            slot="optimize",
        )
        candidate = new_snap.snapshot_id
        if (candidate == parent and not receipt.tool_artifacts) or candidate in snapshots.values():
            runtime.finish_attempt(attempt, "no_change", "No distinct valid memory architecture")
            continue
        diff_obj = runtime.state.diff(candidate, against=parent)
        mutation = dict(snapshot_id=candidate, diff=encode(diff_obj.files))
        runtime.record_candidate(attempt, parent, mutation, source, reference_evaluations=[source.get("evaluation_id")])
        snapshots[attempt] = candidate

    def evaluate(stage, keys, tasks):
        return {
            key: runtime.evaluate(f"{prefix}:{stage}:{key}", snapshots.get(key), "train",
                                  None if key == "parent" else key, tasks)
            for key in keys
        }

    initial = evaluate("initial", snapshots, batch)
    shortlist = _rank_reports(initial, metric)[:config.get("finalists")]
    final = evaluate("final", shortlist, final_batch)
    order = _rank_reports(final, metric)
    winner = next(iter(order), "parent")
    for attempt, candidate in snapshots.items():
        if attempt == "parent":
            continue
        first = initial.get(attempt)
        last = final.get(attempt)
        if objective(first, metric) is None or (last is not None and objective(last, metric) is None):
            runtime.finish_attempt(attempt, "failed", "Incomplete score or Target accounting", candidate=candidate)
            continue
        probes = [first, last] if last is not None else [first]
        runtime.commit_candidate_decision(
            attempt, candidate_id=candidate, status="promoted" if attempt == winner else "rejected",
            reason="MemEvolve tournament winner" if attempt == winner else "Eliminated in MemEvolve tournament",
            candidate_evaluations=[report.get("evaluation_id") for report in probes],
            reference_evaluations=[source.get("evaluation_id")],
        )
    if winner == "parent":
        return state
    return dict(current=snapshots.get(winner), selection=[winner, final.get(winner).get("evaluation_id")])


class Orchestrator:
    @staticmethod
    def run(ctx):
        runtime, config, root = ctx.runtime, ctx.config, ctx.root
        files = runtime.view(root).files
        if not valid_memory(json.loads(files.get(MEMORY, b"null"))) or not valid_policy(
            json.loads(files.get(POLICY, b"null"))
        ):
            raise ValueError("MemEvolve requires valid initial memory and retrieval files")
        baseline = runtime.evaluate("baseline", root, "val")
        if not baseline.get("complete"):
            return runtime.finish_selected(runtime.stop_reason() or "baseline_failed", [], None)
        start, imported = runtime.import_round("memevolve")
        state = imported or dict(current=root, selection=None)
        tasks = [task.task_id for task in runtime.tasks if task.split == "train"]
        size = config.get("batch_size")
        limit = min(config.get("rounds"), len(tasks) // (2 * size), runtime.max_attempts // config.get("candidates"))
        reason = "stream_finished"
        for index in runtime.rounds("memevolve", start, divisor=config.get("candidates"), limit=limit):
            if index >= limit:
                break
            offset = 2 * size * index
            batch = tasks[offset:offset + size]
            sampled = Random(runtime.config.get("run_seed", 0) + index).sample(batch, config.get("resample"))
            final_batch = sampled + tasks[offset + size:offset + 2 * size]
            try:
                outcome = _round(runtime, config, index, state, batch, final_batch)
                if outcome is None:
                    reason = runtime.stop_reason() or "incomplete_train"
                    break
                state = outcome
                runtime.commit_round("memevolve", index, state, [state.get("current")])
            except BudgetExhausted as exc:
                reason = runtime.stop_reason() or str(exc)
                break
            if runtime.stop_reason():
                reason = runtime.stop_reason()
                break
        if state.get("selection"):
            attempt, evaluation = state.get("selection")
            return runtime.finish_candidate_search(reason, retained_attempts=[attempt],
                                                   selected_attempt=attempt, evaluation_id=evaluation)
        return runtime.finish_selected(reason, [root], root, selected_evaluation=baseline.get("evaluation_id"))
