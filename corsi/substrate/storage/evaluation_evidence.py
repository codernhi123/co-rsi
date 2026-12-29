# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Durable evaluation identity and committed artifact verification helpers."""

from __future__ import annotations

import hashlib
import json
from pathlib import PurePosixPath

from corsi.contracts.validation import InvalidEvaluationResult, validate_formal_evaluation
from corsi.substrate.storage._archive_storage import read_regular


def evaluation_token(run_id, evaluation_id):
    return hashlib.sha256(repr((run_id, evaluation_id)).encode()).hexdigest()


def manual_evaluation_key(evaluation_id):
    return "manual-evaluation:" + hashlib.sha256(evaluation_id.encode()).hexdigest()


def verified_evaluation_facts(archive, event):
    """Match the committed plan, terminal items and report before applying a completeness policy."""
    report_path = event.get("metadata", {}).get("report_path")
    directory = PurePosixPath(report_path).parent if report_path else None
    facts = []
    path = None
    for index, ref in enumerate(event["artifacts"]):
        path = ref["path"]
        if directory is None or PurePosixPath(path) != directory / f"{index}.json":
            break
        data = read_regular(archive.directory, path)
        if hashlib.sha256(data).hexdigest() != ref["sha256"]:
            raise InvalidEvaluationResult("Decision evidence digest differs from its committed artifact")
        facts.append(json.loads(data))
        if path == report_path:
            break
    missing_plan_or_report = len(facts) < 2 or facts[0]["kind"] != "plan" or facts[-1]["kind"] != "report"
    if missing_plan_or_report or path != report_path:
        raise InvalidEvaluationResult("Decision evidence requires committed evaluation facts and plan")
    plan, report = facts[0], facts[-1]["report"]
    fields = ("run_id", "evaluation_id", "snapshot_id", "split", "attempt_id", "conditions_id")
    if any(plan[field] != report[field] for field in fields):
        raise InvalidEvaluationResult("Evaluation report differs from its plan")
    if (
        report["run_id"] != event["run_id"]
        or report["evaluation_id"] != event["evaluation_id"]
        or report["attempt_id"] != event.get("attempt_id")
    ):
        raise InvalidEvaluationResult("Evaluation report differs from its plan")
    items = {}
    for fact in facts[1:-1]:
        if fact["kind"] == "item":
            item = fact["item"]
            items[item["task_id"], item["repetition"]] = item
    if items != {(item["task_id"], item["repetition"]): item for item in report["items"]}:
        raise InvalidEvaluationResult("Evaluation report differs from its committed items")
    return plan, report


def verified_managed_report(archive, event):
    """Only complete formal reports are eligible for managed decisions."""
    plan, report = verified_evaluation_facts(archive, event)
    return validate_formal_evaluation(
        report,
        snapshot_id=event["snapshot"]["snapshot_id"],
        split=event["purpose"],
        conditions=plan["conditions"],
    )
