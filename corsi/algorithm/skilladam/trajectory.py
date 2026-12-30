# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Condense CO-RSI S-05 Train evaluation reports into SkillAdam Markdown trajectories."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.orchestration.operator.shared.evidence import (
    extract_train_item_evidence,
    format_trace_events,
    sanitize_train_report,
    truncate_head_tail,
)


def _render_query(public_input: Any, observed_prompt: str, max_chars: int) -> str:
    if observed_prompt.strip():
        return truncate_head_tail(observed_prompt.strip(), max_chars, label="query truncated")
    if isinstance(public_input, str) and public_input.strip():
        return truncate_head_tail(public_input.strip(), max_chars, label="query truncated")
    if isinstance(public_input, Mapping):
        for key in ("question", "prompt", "query", "instruction", "input", "problem"):
            val = public_input.get(key)
            if isinstance(val, str) and val.strip():
                extras = {k: v for k, v in public_input.items() if k != key and v not in (None, "", [], {})}
                if not extras:
                    return truncate_head_tail(val.strip(), max_chars, label="query truncated")
                dumped = json.dumps(extras, ensure_ascii=False, sort_keys=True)
                return truncate_head_tail(f"{val.strip()}\nContext: {dumped}", max_chars, label="query truncated")
        return truncate_head_tail(
            json.dumps(dict(public_input), ensure_ascii=False, sort_keys=True),
            max_chars,
            label="query truncated",
        )
    return "(query unavailable)"


def _outcome_label(item: Mapping[str, Any], primary_metric: str, direction: str) -> str:
    status = str(item.get("status") or "unknown")
    scores = item.get("scores")
    if status != "graded" or not isinstance(scores, Mapping):
        return f"failure (status={status})"
    score_bits = ", ".join(f"{k}={v}" for k, v in sorted(scores.items()))
    val = scores.get(primary_metric)
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return f"graded ({score_bits})"
    is_good = float(val) >= 0.5 if direction == "maximize" else float(val) <= 0.5
    tag = "success" if is_good else "failure"
    return f"{tag} ({score_bits})"


def condense_train_trajectories(
    train_report: Mapping[str, Any],
    public_inputs: Mapping[str, Any],
    *,
    primary_metric: str = "correct",
    direction: str = "maximize",
    max_trace_chars: int = 3000,
    max_evidence_chars: int = 24000,
) -> list[dict[str, str]]:
    """Convert S-05-sanitized Train items into ordered Markdown trajectory summaries."""
    sanitized = sanitize_train_report(train_report)
    items: Sequence[Any] = sanitized.get("items") or ()
    per_item_cap = max(600, max_evidence_chars // max(1, len(items)))
    trajectories: list[dict[str, str]] = []

    for raw_item in items:
        if not isinstance(raw_item, Mapping):
            continue
        task_id = str(raw_item.get("task_id") or "")
        evidence = extract_train_item_evidence(raw_item)
        query = _render_query(
            public_inputs.get(task_id, raw_item.get("public_input")),
            str(evidence.get("task_prompt") or ""),
            min(1600, per_item_cap),
        )
        answer = str(evidence.get("answer") or "").strip()
        trace = evidence.get("trace")
        feedback = evidence.get("feedback")
        error = str(evidence.get("error") or "").strip()
        label = _outcome_label(raw_item, primary_metric, direction)

        sections = [f"## Query\n\n{query}"]
        if trace not in (None, "", [], {}):
            formatted_trace = format_trace_events(trace, min(max_trace_chars, per_item_cap))
            sections.append(f"## Execution Trace\n\n{formatted_trace}")
        if answer:
            sections.append(
                f"## Final Answer\n\n{truncate_head_tail(answer, min(1600, per_item_cap), label='answer truncated')}"
            )
        outcome_lines = ["## Outcome", f"- Label: {label}"]
        if feedback not in (None, "", [], {}):
            fb_str = feedback if isinstance(feedback, str) else json.dumps(feedback, ensure_ascii=False, sort_keys=True)
            outcome_lines.append(f"- Public Feedback: {truncate_head_tail(fb_str, 800, label='feedback truncated')}")
        if error:
            outcome_lines.append(f"- Execution Error: {truncate_head_tail(error, 400, label='error truncated')}")
        sections.append("\n".join(outcome_lines))

        markdown = truncate_head_tail("\n\n".join(sections), per_item_cap, label="trajectory truncated")
        trajectories.append({"case_id": task_id, "markdown": markdown, "answer": answer, "outcome": label})

    return trajectories
