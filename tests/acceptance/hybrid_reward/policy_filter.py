# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PersonaMem-v2 acceptance study light-harness Filter function (`task_function_filter`)."""

from __future__ import annotations

import re
from typing import Any

from corsi.contracts.models import Decision, validate_relative_path
from corsi.substrate.configuration import fields, integer, number, text
from corsi.substrate.storage.change_summary import summarize_change


def normalize_light_policy_filter(parameters: Any, *, base_dir: Any) -> dict[str, Any]:
    """Validate parameters for `light_policy_filter`."""
    _ = base_dir
    opts = fields(
        parameters,
        {"policy_file": "policy.md", "max_chars": 3500, "similarity_threshold": 0.92},
    )
    opts["policy_file"] = text(opts.get("policy_file"), "policy_file")
    validate_relative_path(opts["policy_file"])
    integer(opts.get("max_chars"), "max_chars", 64)
    sim = number(opts.get("similarity_threshold"), "similarity_threshold")
    if not 0.0 < sim <= 1.0:
        raise ValueError("similarity_threshold must be in (0, 1]")
    return opts


def light_policy_filter(
    parent: Any,
    candidate: Any,
    diff: Any,
    rollout: Any,
    ctx: Any,
    *,
    policy_file: str = "policy.md",
    max_chars: int = 3500,
    similarity_threshold: float = 0.92,
) -> Decision:
    """Deterministic zero-probe Light-Harness filter: novelty, size cap, and zero task-ID leak."""
    raw = candidate.files.get(policy_file)
    if raw is None:
        return Decision(False, f"Missing {policy_file}")
    try:
        content = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
    except UnicodeDecodeError:
        return Decision(False, f"{policy_file} must be valid UTF-8")
    if not content.strip():
        return Decision(False, f"{policy_file} must be nonempty")
    if len(content) > max_chars:
        return Decision(False, f"{policy_file} exceeds light-harness cap ({len(content)} > {max_chars} chars)")
    if re.search(r"\bpm2-\d+\b", content, re.IGNORECASE):
        return Decision(False, f"{policy_file} leaked task identifier")
    if parent.files.get(policy_file) == raw:
        return Decision(False, f"No actual edit to {policy_file}")

    summary = summarize_change(parent, candidate, diff, rollout.get("conditions"))
    current = set(summary.tokens)
    for previous in getattr(ctx, "history", None) or ():
        if (previous.parent_id, previous.conditions_id) != (summary.parent_id, summary.conditions_id):
            continue
        old = set(previous.tokens)
        sim = len(current & old) / len(current | old) if (current | old) else 1.0
        if previous.fingerprint == summary.fingerprint or sim >= similarity_threshold:
            return Decision(False, f"Repeated change; similarity={sim:.4f}")
    return Decision(True, f"Light harness valid ({len(content)} chars <= {max_chars})")
