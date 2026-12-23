# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Relate SWE-bench scored traces to the committed mutation manifest."""

from collections import defaultdict
from functools import cache

from corsi.contracts.trace_evidence import evaluation_observations
from corsi.report.reporting import archive_evaluation, committed_call_artifact


def uses_trace_manifest(operators):
    binding = operators.get("optimize") or {}
    return (binding.get("module"), binding.get("name")) in {
        ("corsi.algorithm.ahe.swebench.operators.optimize.jiuwenswarm_ahe", "AHEJiuwenSwarmMutator"),
        ("library.domains.swebench.operators.optimize.jiuwenswarm_ahe", "AHEJiuwenSwarmMutator"),
    }


def _task_key(item):
    return item["task_id"], item["repetition"]


def _paired_items(before, after):
    candidates = {_task_key(item): item for item in after}
    return [
        dict(
            task_id=item["task_id"],
            repetition=item["repetition"],
            parent=item,
            candidate=candidates.get(_task_key(item)),
        )
        for item in before
        if _task_key(item) in candidates
    ]


def _observed_metric(item, metric):
    if metric == "first_successful_write":
        if type(item.get("write_rejections")) is int and metric in item:
            return item[metric] is not None
        return None
    return item.get(metric)


def _trace_attribution(manifest, paired_items):
    pairs = {_task_key(item): item for item in paired_items}
    changes = []
    for change in (manifest or {}).get("changes", ()):
        plan = change.get("target_behavior")
        if not plan or not change.get("trace_references"):
            continue
        metric, direction = plan["metric"], plan["direction"]
        checks = []
        for baseline in plan["baselines"]:
            identity = _task_key(baseline)
            pair = pairs.get(identity, {})
            before = _observed_metric(pair.get("parent", {}), metric)
            after = _observed_metric(pair.get("candidate", {}), metric)
            status = "unobserved"
            if before is not None and after is not None and before == baseline["value"]:
                changed = after > before if direction == "increase" else after < before
                status = "expectation_observed" if changed else "expectation_not_observed"
            checks.append(dict(task_id=identity[0], repetition=identity[1], before=before, after=after, status=status))
        changes.append(dict(path=change["path"], trace_references=change["trace_references"], **plan, checks=checks))
    return changes


def _train_evaluations(terminal, evaluations, run_id):
    local_ids = (ref["evaluation_id"] for ref in terminal.get("evaluation_refs", ()) if ref["run_id"] == run_id)
    recorded = (evaluations[evaluation_id] for evaluation_id in local_ids if evaluation_id in evaluations)
    return {evaluation["snapshot_id"]: evaluation["evaluation_id"] for evaluation in recorded if evaluation["complete"]}


def collect(archive, report, attributed_attempts):
    evidence = defaultdict(list)
    evaluations = {}
    probe_ids = defaultdict(list)
    for evaluation in report["evaluations"]:
        conditions = evaluation.get("conditions") or {}
        if evaluation["split"] != "train" or not conditions.get("grader", "").startswith("swebench:"):
            continue
        evaluation_id = evaluation["evaluation_id"]
        evaluations[evaluation_id] = evaluation
        attempt_id, separator, _ = evaluation_id.partition(":probe:")
        if separator:
            probe_ids[attempt_id].append(evaluation_id)

    @cache
    def observations(evaluation_id):
        recorded = archive_evaluation(archive, evaluation_id)
        return evaluation_observations(recorded) if recorded is not None else {}

    call_artifacts = report["call_artifacts"]
    for attempt in report["attempts"]:
        attempt_id = attempt["attempt_id"]
        manifest = committed_call_artifact(archive, call_artifacts, attempt_id + ":optimize", "ahe-manifest")
        if manifest is None and attempt_id not in attributed_attempts:
            continue
        probes = probe_ids.get(attempt_id, ())
        terminal = (attempt["terminal"] or {}).get("event", {})
        parent = (terminal.get("parent") or {}).get("snapshot_id")
        candidate = (terminal.get("candidate") or {}).get("snapshot_id")
        by_snapshot = _train_evaluations(terminal, evaluations, archive.run_id)
        parent_id, candidate_id = by_snapshot.get(parent), by_snapshot.get(candidate)
        candidate_tasks = observations(candidate_id).get("tasks", ()) if candidate_id is not None else ()
        paired = []
        if parent_id is not None and candidate_id is not None:
            paired = _paired_items(observations(parent_id).get("tasks", ()), candidate_tasks)
        if paired:
            evidence["train_observations"].append(
                dict(
                    attempt_id=attempt_id,
                    parent_evaluation_id=parent_id,
                    candidate_evaluation_id=candidate_id,
                    tasks=paired,
                )
            )
        changes = _trace_attribution(manifest, paired)
        dsh_source = (manifest or {}).get("dsh_source_evidence")
        if changes or dsh_source:
            trace = dict(attempt_id=attempt_id, changes=changes)
            if dsh_source:
                trace["dsh_source_evidence"] = dsh_source
            evidence["trace_attribution"].append(trace)

        if candidate is None or not probes:
            continue
        by_task = {_task_key(item): item for item in candidate_tasks}
        for evaluation_id in probes:
            observed = observations(evaluation_id)
            if observed.get("snapshot_id") != candidate:
                continue
            evidence["prompt_observations"].append(
                dict(
                    attempt_id=attempt_id,
                    kind="historical_behavior_probe",
                    evaluation_id=evaluation_id,
                    snapshot_id=candidate,
                    known_model_calls=observed["known_model_calls"],
                    known_tokens=observed["known_tokens"],
                    tasks=[
                        dict(
                            task_id=probe["task_id"],
                            repetition=probe["repetition"],
                            probe=probe,
                            train=by_task.get(_task_key(probe), {}),
                        )
                        for probe in observed["tasks"]
                    ],
                )
            )
    return dict(evidence)
