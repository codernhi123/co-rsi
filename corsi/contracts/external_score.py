# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional execution-time scoring; only the Benchmark accepts official scores."""

import copy
import math
from typing import Literal, NotRequired, TypedDict


class ExternalScoreReceipt(TypedDict):
    schema_version: Literal[1]
    snapshot_id: str
    task_id: str
    content_id: str
    repetition: int
    conditions_id: str
    scores: dict[str, float]
    artifacts: list[dict]
    evidence: NotRequired[dict]
    public_feedback: NotRequired[dict]


def validate_score_receipt(receipt, identity, artifacts, *, conditions_id=None, metrics=None):
    """Validate association and declared evidence, without trusting scoring policy."""
    required = {"schema_version", "snapshot_id", "task_id", "content_id", "repetition",
                "conditions_id", "scores", "artifacts"}
    if not isinstance(receipt, dict) or not required <= receipt.keys():
        raise ValueError("External score receipt is missing required fields")
    if type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1:
        raise ValueError("Unsupported external score receipt version")
    for key in ("snapshot_id", "task_id", "content_id", "repetition"):
        if type(receipt[key]) is not type(identity[key]) or receipt[key] != identity[key]:
            raise ValueError("External score receipt execution identity mismatch")
    condition = receipt["conditions_id"]
    if not isinstance(condition, str) or not condition:
        raise ValueError("External score receipt conditions mismatch")
    if conditions_id is not None and condition != conditions_id:
        raise ValueError("External score receipt conditions mismatch")
    scores = receipt["scores"]
    if not isinstance(scores, dict) or not scores:
        raise ValueError("External score receipt requires metrics")
    if any(not isinstance(k, str) or not k or type(v) not in (int, float) or not math.isfinite(v)
           for k, v in scores.items()):
        raise ValueError("External score receipt requires finite numeric metrics")
    if metrics is not None and set(scores) != set(metrics):
        raise ValueError("External score receipt metrics mismatch")
    refs = receipt["artifacts"]
    if not isinstance(refs, list) or any(
        not isinstance(ref, dict) or set(ref) != {"path", "sha256"} or ref not in artifacts for ref in refs
    ):
        raise ValueError("External score evidence is not a declared execution artifact")
    return copy.deepcopy(receipt)
