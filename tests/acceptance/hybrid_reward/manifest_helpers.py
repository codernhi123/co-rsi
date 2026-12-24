# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline experiment/test helpers for deterministic self-supervised draft confirmation.

Kept strictly outside `corsi.adapters.benchmark.judge.planning` so formal S-39 freezing
paths enforce explicit human coverage review and never auto-activate model proposals.
"""

from __future__ import annotations

from typing import Any

from corsi.adapters.benchmark.judge.planning import confirm


def build_auto_resolutions(draft_bundle: dict[str, Any]) -> dict[str, str]:
    """Build deterministic coverage/ambiguity attestations for offline ablation/test fixtures."""
    resolutions: dict[str, str] = {}
    for review_row in draft_bundle.get("coverage_review") or ():
        tid = review_row.get("task_id")
        for item in review_row.get("items") or ():
            cov = item.get("coverage")
            amb = item.get("ambiguities") or ()
            if cov != "full_literal" or amb:
                key = f"{tid}:{item.get('id')}"
                notes: list[str] = []
                if cov != "full_literal":
                    notes.append(f"clause_coverage={cov}:non_grading_context_or_delegated_to_declared_checks")
                if amb:
                    notes.append("prompt_wording_bounded_by_explicit_checks:" + ",".join(amb))
                resolutions[key] = "; ".join(notes)
    return resolutions


def confirm_self_supervised(
    draft_bundle: dict[str, Any], *, reviewer: str = "offline-ablation-fixture"
) -> dict[str, Any]:
    """Confirm an offline test/ablation draft bundle using `build_auto_resolutions`."""
    expected = draft_bundle.get("digest")
    resolutions = build_auto_resolutions(draft_bundle)
    return confirm(draft_bundle, reviewer=reviewer, expected_digest=expected, resolutions=resolutions)
