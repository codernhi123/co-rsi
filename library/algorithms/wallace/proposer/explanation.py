# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build and parse Wallace RSI's post-edit explanation call."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import yaml

from library.algorithms.wallace.surfaces import HarnessSurfaces

from .model_bridge import clip_marker, parse_reply_mapping
from .prompt import render_harness
from .system_prompts import explanation_prompt as prompts


def render_notes(notes: Sequence[Mapping[str, Any]]) -> str:
    """Render the proposer's per-edit notes block in commit order."""
    lines = [prompts.NOTES_HEADER]
    if not notes:
        lines.append(prompts.NO_NOTES)
    for number, note in enumerate(notes, start=1):
        item = f'{note.get("surface", "")} "{note.get("name", "")}"'
        if note.get("path"):
            item += f', file "{note.get("path")}"'
        if note.get("round"):
            item += prompts.NOTE_REPAIR_ROUND.format(round=note.get("round"))
        raw_targets = note.get("target_task_ids") or ()
        targets = ", ".join(str(task_id) for task_id in raw_targets) or prompts.NO_TARGETS
        text = str(note.get("explanation") or "").strip() or prompts.NO_NOTE
        lines.append(
            prompts.NOTE.format(
                number=number,
                operation=note.get("operation", ""),
                item=item,
                targets=targets,
                note=text,
            )
        )
    return "\n".join(lines)


def render_summaries(summaries: Sequence[Mapping[str, Any]]) -> str:
    """Render the proposer's final summary and any repair-round summaries."""
    lines = [prompts.SUMMARIES_HEADER]
    shown = [summary for summary in summaries if str(summary.get("text") or "").strip()]
    if not shown:
        lines.append(prompts.NO_SUMMARIES)
    for summary in shown:
        number = int(summary.get("round") or 0)
        header = prompts.REPAIR_SUMMARY.format(round=number) if number else prompts.FINAL_SUMMARY
        body = str(summary.get("text") or "").strip()
        lines.extend([header, f'<summary round="{number}">', body, "</summary>"])
    return "\n".join(lines)


def build_explanation_messages(
    *,
    node_id: str,
    derived_from_id: str,
    hypothesis: str,
    surfaces: HarnessSurfaces,
    diff_text: str,
    notes: Sequence[Mapping[str, Any]],
    summaries: Sequence[Mapping[str, Any]],
    max_item_chars: int,
    max_diff_chars: int,
    max_skill_chars: int | None = None,
) -> list[dict[str, str]]:
    """Construct system + user messages for the post-edit explanation call."""
    diff = diff_text.rstrip()
    user = "\n\n".join(
        [
            "\n".join(
                [
                    prompts.HYPOTHESIS_HEADER.format(derived_from_id=derived_from_id),
                    hypothesis.strip() or prompts.NO_HYPOTHESIS,
                ]
            ),
            render_harness(
                node_id,
                surfaces,
                max_item_chars=max_item_chars,
                label=prompts.HARNESS_LABEL,
                max_skill_chars=max_skill_chars,
            ),
            "\n".join(
                [
                    prompts.DIFF_HEADER.format(derived_from_id=derived_from_id, node_id=node_id),
                    "<diff>",
                    clip_marker(diff, max_diff_chars) if diff else prompts.NO_DIFF,
                    "</diff>",
                ]
            ),
            render_notes(notes),
            render_summaries(summaries),
            prompts.EXPLANATION_INSTRUCTION.format(node_id=node_id, derived_from_id=derived_from_id),
        ]
    )
    return [
        {"role": "system", "content": prompts.explanation_system_prompt()},
        {"role": "user", "content": user},
    ]


def parse_explanation(text: str) -> str:
    """Parse ``{"explanation": "..."}`` from the model reply; raise ValueError if missing."""
    try:
        data = parse_reply_mapping(text)
    except (ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"reply is not one JSON object: {exc}") from exc
    explanation = str(data.get("explanation") or "").strip()
    if not explanation:
        raise ValueError("reply has no explanation")
    return explanation
