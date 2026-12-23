# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build official predictions and interpret single-instance evaluation reports."""

import hashlib
import json


class ScoringError(RuntimeError):
    """The evaluator did not establish a reliable score."""


class DependencySetupError(ScoringError):
    """The evaluator stopped while fetching dependencies before container launch."""


class OfflineDependencyError(ScoringError):
    """A required frozen scoring dependency is unavailable with networking disabled."""


def prediction(instance_id: str, patch: str) -> dict:
    """Return the prediction consumed by the official SWE-bench evaluator."""
    return {
        "instance_id": instance_id,
        "model_name_or_path": "corsi",
        "model_patch": patch if patch.strip() else "",
    }


def scoring_identity(record: dict, *, dataset_digest: str, evaluator_id: str) -> str:
    """Identify a prediction in a pinned scoring environment."""
    payload = json.dumps([dataset_digest, evaluator_id, record], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def score_report(instance_id: str, report: dict, *, patch_apply_failed: bool = False) -> dict:
    """Return a score only when the official report establishes an outcome."""
    if report.get("submitted_ids") != [instance_id]:
        raise ScoringError(f"Unexpected SWE-bench submission for {instance_id}")
    for key in ("infra_failure_ids", "ambiguous_failure_ids"):
        if instance_id in report.get(key, []):
            raise ScoringError(f"SWE-bench evaluation failed for {instance_id}: {key}")
    if instance_id in report.get("error_ids", []):
        if patch_apply_failed:
            return {"status": "patch_apply_failed", "resolved": 0.0}
        raise ScoringError(f"SWE-bench evaluation failed for {instance_id}: error_ids")

    outcomes = {
        "resolved_ids": ("resolved", 1.0),
        "unresolved_ids": ("unresolved", 0.0),
        "empty_patch_ids": ("empty_patch", 0.0),
    }
    matches = [outcome for key, outcome in outcomes.items() if instance_id in report.get(key, [])]
    if len(matches) != 1:
        raise ScoringError(f"Missing or conflicting SWE-bench outcome for {instance_id}")
    status, score = matches[0]
    return {"status": status, "resolved": score}
