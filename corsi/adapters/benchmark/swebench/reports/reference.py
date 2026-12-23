# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build Train trace references from committed SWE-bench evaluations."""

import json
from hashlib import sha256
from pathlib import Path

from corsi.adapters.benchmark.swebench import EVALUATOR_VERSION
from corsi.adapters.benchmark.swebench.trace import scored_trace
from corsi.contracts.trace_evidence import (
    git_patch_reference,
    scored_execution,
    trace_event_groups,
    trace_group_priority,
    trace_observations,
)
from corsi.report.reporting import committed_runtime, open_committed_archive, read_report
from corsi.substrate.storage._archive_storage import artifact_digest, read_regular


def _read_verified(root, ref):
    data = read_regular(root, ref["path"])
    if sha256(data).hexdigest() != ref["sha256"]:
        raise ValueError("SWE-bench artifact changed: " + ref["path"])
    return json.loads(data)


def _patch_digest(root, item):
    execution, _ = scored_execution(item)
    reference = git_patch_reference(execution)
    if reference is None:
        raise ValueError("SWE-bench execution has no named Git patch")
    return artifact_digest(root, reference["path"])


def _read_evaluation(run, evaluation_id):
    from corsi.kernel.state.run import validate

    root = Path(run).resolve(strict=True) / "run"
    archive = open_committed_archive(root)
    identity = committed_runtime(archive, "recipe:identity")
    if not isinstance(identity, dict) or identity.get("run_id") != archive.run_id:
        raise ValueError("SWE-bench evaluation has no matching committed Recipe identity")
    validate(root, identity)
    record = archive.evaluation(evaluation_id)
    if record is None:
        raise ValueError("No committed SWE-bench evaluation: " + evaluation_id)
    event = record["event"]
    path = event.get("metadata", {}).get("report_path")
    if path is not None:
        references = [ref for ref in event["artifacts"] if ref["path"] == path]
    else:
        references = [ref for ref in reversed(event["artifacts"]) if ref["path"].startswith("evaluations/")]
    facts = (_read_verified(root, ref) for ref in references)
    report = next((fact["report"] for fact in facts if fact.get("kind") == "report"), None)
    grader = f"swebench:{EVALUATOR_VERSION}"
    invalid_report = "Expected a committed official SWE-bench report: " + evaluation_id
    if report is None or report["conditions"]["grader"] != grader or event["conditions"]["grader_id"] != grader:
        raise ValueError(invalid_report)
    report_identity = (report["run_id"], report["evaluation_id"], report["snapshot_id"], report["split"])
    if report_identity != (archive.run_id, evaluation_id, event["snapshot"]["snapshot_id"], event["purpose"]):
        raise ValueError(invalid_report)
    return root, archive, report


def read_evaluation(run, evaluation_id):
    """Load a current official evaluation and its public run report."""
    root, _, report = _read_evaluation(run, evaluation_id)
    return root, read_report(root), report


def _freeze_reference_events(events, limit):
    """Keep related calls and outcomes together within the configured event limit."""
    if len(events) <= limit:
        return events
    groups = trace_event_groups(events)
    edges = [index for offset in range((len(groups) + 1) // 2) for index in (offset, len(groups) - 1 - offset)]
    priority = sorted(dict.fromkeys(edges), key=lambda index: trace_group_priority(groups[index]))
    selected = []
    for index in priority:
        group = groups[index]
        if len(selected) + len(group) <= limit:
            selected.extend(group)
    return [dict(omitted_events=len(events) - len(selected)), *sorted(selected, key=lambda event: event["trace_index"])]


def read_reference(run, expected_tasks, *, allow_subset=False, expected_release=None, max_frozen_events=None):
    """Verify every DSH score and executable trace against the official run archive."""
    root, archive, report = _read_evaluation(run, "frozen-test")
    conditions = report["conditions"]
    content_ids = dict(conditions["tasks"])
    expected_tasks = set(expected_tasks)
    selected = expected_tasks <= content_ids.keys() if allow_subset else content_ids.keys() == expected_tasks
    if report["split"] != "test" or not report["complete"] or not selected:
        raise ValueError("DSH reference and declared Train conditions differ")
    items = []
    for item in report["items"]:
        task = item["task_id"]
        if task not in expected_tasks:
            continue
        content_id = content_ids.get(task)
        evidence = scored_trace(item, backend="dsh", content_id=content_id, private_grade=True)
        if evidence is None:
            raise ValueError("DSH reference has no scored trace for " + task)
        trace = _read_verified(root, evidence["trace"])["trace"]
        grade = _read_verified(root, evidence["grade"])
        if (not any(event.get("agent_id") == "dsh" for event in trace)
            or _patch_digest(root, item) != evidence["patch_sha256"] or grade["resolved"] != evidence["resolved"]):
            raise ValueError("DSH reference output and official grade differ for " + task)
        if expected_release is not None and not any(
            event.get("type") == "runtime_identity" and event.get("agent_id") == "dsh"
            and event.get("release") == expected_release and event.get("artifact") is None for event in trace
        ):
            raise ValueError("Scored DSH runtime differs from the reference source for " + task)
        evidence.update(trace_observations(trace, "dsh"))
        if max_frozen_events is not None:
            evidence["events"] = _freeze_reference_events(evidence["events"], max_frozen_events)
        items.append(
            dict(
                task_id=task,
                content_id=content_id,
                repetition=item["repetition"],
                evidence=evidence,
            )
        )
    if {item["task_id"] for item in items} != expected_tasks:
        raise ValueError("DSH Train evidence is incomplete")
    return dict(
        run_id=archive.run_id,
        evaluation_id=report["evaluation_id"],
        snapshot_id=report["snapshot_id"],
        items=items,
    )


def read_historical_parent(run, expected_tasks):
    """Verify the initial JiuwenSwarm parent's scored Train traces for diagnosis."""
    root, archive, report = _read_evaluation(run, "attempt-0:train")
    committed_root = committed_runtime(archive, "recipe:root") or {}
    content_ids = dict(report["conditions"]["tasks"])
    expected_tasks = set(expected_tasks)
    from_initial_train = (report["split"], report["snapshot_id"]) == ("train", committed_root.get("root_id"))
    if not from_initial_train or not report["complete"] or not expected_tasks <= content_ids.keys():
        raise ValueError("Historical JiuwenSwarm Train report does not cover the requested tasks")
    items = []
    for item in report["items"]:
        task = item["task_id"]
        if task not in expected_tasks:
            continue
        content_id = content_ids.get(task)
        evidence = scored_trace(item, backend="jiuwenswarm", content_id=content_id, private_grade=True)
        if evidence is None:
            raise ValueError("Historical JiuwenSwarm report has no scored trace for " + task)
        trace = _read_verified(root, evidence["trace"])
        grade = _read_verified(root, evidence["grade"])
        if _patch_digest(root, item) != evidence["patch_sha256"] or grade["resolved"] != evidence["resolved"]:
            raise ValueError("Historical JiuwenSwarm trace or official grade changed for " + task)
        if isinstance(trace.get("trace"), list):
            evidence.update(trace_observations(trace["trace"], "jiuwenswarm"))
        items.append(dict(task_id=task, repetition=item["repetition"], content_id=content_id, evidence=evidence))
    if {item["task_id"] for item in items} != expected_tasks:
        raise ValueError("Historical JiuwenSwarm Train evidence is incomplete")
    return dict(
        run_id=archive.run_id, evaluation_id=report["evaluation_id"], snapshot_id=report["snapshot_id"], items=items
    )
