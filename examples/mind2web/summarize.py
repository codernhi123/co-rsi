# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read committed step scores. Never assemble a trajectory across runs or repetitions."""

import argparse
import json
import sys
from collections import defaultdict
from statistics import mean

from corsi.adapters.benchmark.mind2web.benchmark import Mind2Web
from corsi.contracts.validation import validate_evaluation, validate_formal_evaluation
from corsi.report.reporting import committed_prepared, open_committed_archive, run_directory
from corsi.substrate.storage.evaluation_evidence import verified_evaluation_facts


def aggregate(items):
    trajectories = defaultdict(list)
    for item in items:
        trajectory, _ = item["task_id"].rsplit("-", 1)
        trajectories[trajectory, item["repetition"]].append(item)
    complete = [
        [step["scores"] for step in steps]
        for steps in trajectories.values()
        if all(step["status"] == "graded" and not step.get("evidence_incomplete") for step in steps)
    ]
    counts = dict(planned=len(trajectories), graded=len(complete))
    if not complete or len(complete) != len(trajectories):
        return dict(trajectories=counts, macro=None, trajectory_sr=None)
    macro = {
        name: mean(mean(step[name] for step in steps) for steps in complete)
        for name in Mind2Web.metrics
    }
    successes = sum(all(step["step_sr"] == 1 for step in steps) for steps in complete)
    return dict(trajectories=counts, macro=macro, trajectory_sr=successes / len(complete))


def summarize(output, evaluation_id):
    archive = open_committed_archive(run_directory(output))
    record = archive.evaluation(evaluation_id)
    if record is None or record["event"]["purpose"] not in ("train", "val"):
        raise ValueError("Expected a committed Train or Validation evaluation")
    event = record["event"]
    archive.validate_artifacts(event["artifacts"])
    if not event.get("metadata", {}).get("report_path"):
        raise ValueError("Missing Mind2Web evaluation report path")
    plan, report = verified_evaluation_facts(archive, event)
    if report["split"] != event["purpose"]:
        raise ValueError("Evaluation split differs from archive")
    snapshot = event["snapshot"]["snapshot_id"]
    if report["complete"]:
        validate_formal_evaluation(report, snapshot_id=snapshot, split=event["purpose"], conditions=plan["conditions"])
    else:
        validate_evaluation(report, snapshot_id=snapshot, conditions=plan["conditions"])
    prepared = committed_prepared(archive)
    if prepared is None:
        raise ValueError("Missing committed Mind2Web preparation")
    conditions = report["conditions"]
    if conditions["grader"] != Mind2Web.grader_id or conditions["runtime"] != prepared["conditions"]["runtime_id"]:
        raise ValueError("Evaluation is not bound to this Mind2Web run")
    expected = {
        (task["task_id"], task["content_id"]) for task in prepared["tasks"] if task["split"] == report["split"]
    }
    if not expected or expected != {tuple(pair) for pair in conditions["tasks"]}:
        raise ValueError("Expected the entire prepared split")
    result = aggregate(report["items"])
    grading = prepared["conditions"]["grading"]
    scored = report["complete"] and result["macro"] is not None
    return dict(
        evaluation_id=evaluation_id, snapshot_id=report["snapshot_id"], split=report["split"],
        mode=grading["mode"], seed=grading["seed"], source=grading["source"],
        status="scored" if scored else "no-score",
        complete_read=archive.tail_offset is None,
        warning=None if archive.tail_offset is None else f"Incomplete archive tail at byte {archive.tail_offset}",
        steps={key: report[key] for key in ("planned", "valid", "errors", "cancelled", "not_started", "coverage")},
        micro=report["metrics"] if scored else None,
        **result,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output")
    parser.add_argument("evaluation_id")
    args = parser.parse_args()
    summary = summarize(args.output, args.evaluation_id)
    json.dump(summary, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if summary["status"] != "scored":
        sys.exit(1)
