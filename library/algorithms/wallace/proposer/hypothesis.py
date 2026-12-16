# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Build and parse Wallace RSI's pre-edit hypothesis call."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import yaml

from library.algorithms.wallace.digester.cleaner import Wrapper
from library.algorithms.wallace.surfaces import HarnessSurfaces

from .model_bridge import one_line, parse_reply_mapping
from .prompt import format_result_count, render_harness, render_task_wrapper, result_line
from .system_prompts import hypothesis_prompt as prompts


def build_hypothesis_messages(
    *,
    node_id: str,
    surfaces: HarnessSurfaces,
    parent_results: Mapping[str, Mapping[str, Any]],
    focus: Sequence[str],
    digests: Mapping[str, str],
    max_item_chars: int,
    max_skill_chars: int | None = None,
    wrapper: Wrapper | None = None,
) -> list[dict[str, str]]:
    """Construct system + user messages for the pre-edit hypothesis call."""
    results = [prompts.RESULTS_HEADER.format(node_id=node_id)]
    results.extend(result_line(task_id, parent_results) for task_id in focus)
    blocks = [prompts.FOCUS_TASKS_HEADER.format(count=len(focus))]
    shown = render_task_wrapper(wrapper)
    if shown:
        blocks.append(shown)
    for number, task_id in enumerate(focus, start=1):
        result = format_result_count(parent_results.get(task_id))
        digest = str(digests.get(task_id) or "").strip() or prompts.NO_DIGEST
        blocks.append(
            prompts.FOCUS_TASK.format(number=number, task_id=task_id, result=result, digest=digest)
        )
    user = "\n\n".join(
        [
            render_harness(
                node_id,
                surfaces,
                max_item_chars=max_item_chars,
                label=prompts.HARNESS_LABEL,
                max_skill_chars=max_skill_chars,
            ),
            "\n".join(results),
            "\n\n".join(blocks),
            prompts.HYPOTHESIS_INSTRUCTION.format(node_id=node_id),
        ]
    )
    return [
        {"role": "system", "content": prompts.hypothesis_system_prompt()},
        {"role": "user", "content": user},
    ]


def parse_hypothesis(text: str) -> str:
    """Parse ``{"claims": [...]}`` into a bulleted hypothesis string; raise ValueError if missing."""
    try:
        data = parse_reply_mapping(text)
    except (ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"reply is not one JSON object: {exc}") from exc
    raw = data.get("claims")
    if not isinstance(raw, list):
        raise ValueError("reply has no claims list")
    claims = [one_line(claim) for claim in raw if isinstance(claim, str) and claim.strip()]
    if not claims:
        raise ValueError("reply has no claim")
    return "\n".join(f"- {claim}" for claim in claims)
