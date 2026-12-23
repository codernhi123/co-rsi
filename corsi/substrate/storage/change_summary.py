# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic summaries of Scope-visible changes for scoped novelty checks."""

import difflib
import hashlib
import json
import re

from corsi.contracts.models import ChangeSummary


def conditions_id(conditions):
    return hashlib.sha256(json.dumps(conditions, sort_keys=True).encode()).hexdigest()


def summarize_change(parent, candidate, diff, conditions):
    content = []
    tokens = set()
    for change in sorted(diff, key=lambda item: item.path):
        before = parent.files.get(change.path)
        after = candidate.files.get(change.path)
        content.append(
            (
                change.path,
                change.kind,
                None if before is None else before.hex(),
                None if after is None else after.hex(),
            )
        )
        tokens.add(f"path:{change.path}:{change.kind}")
        lines = difflib.ndiff(
            (before or b"").decode("utf-8", errors="replace").splitlines(),
            (after or b"").decode("utf-8", errors="replace").splitlines(),
        )
        for line in lines:
            if line.startswith(("+ ", "- ")):
                tokens.update(f"{change.path}:{line[0]}:{token}" for token in re.findall(r"\w+|[^\w\s]", line[2:]))
    fingerprint = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    return ChangeSummary(parent.snapshot_id, conditions_id(conditions), fingerprint, tuple(sorted(tokens)))
