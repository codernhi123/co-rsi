# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Few-shot demo bootstrapping, set construction, and prompt composition for MIPROv2.

Aligns with DSPy ``create_n_fewshot_demo_sets`` (``dspy/teleprompt/utils.py``)
while strictly honoring CO-RSI S-05 Train/Val/Test isolation boundaries.
"""

from __future__ import annotations

import json
import random
import re
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.algorithm.miprov2.config import (
    DEFAULT_DEMO_END_MARKER,
    DEFAULT_DEMO_HEADER,
    DEFAULT_DEMO_START_MARKER,
)
from corsi.orchestration.operator.shared.evidence import extract_train_item_evidence, truncate_head_tail

_REFERENCE_ANSWER_KEYS = (
    "reference_answer",
    "reference_answers",
    "gold_answer",
    "expected_answer",
    "ground_truth",
    "target_answer",
)

_DEMO_BLOCK_RE = re.compile(
    re.escape(DEFAULT_DEMO_START_MARKER) + r".*?" + re.escape(DEFAULT_DEMO_END_MARKER),
    re.DOTALL,
)


def _render_query(task_input: Any, observed_prompt: str, max_chars: int) -> str:
    if observed_prompt.strip():
        return truncate_head_tail(observed_prompt.strip(), max_chars, label="input truncated")
    if isinstance(task_input, str) and task_input.strip():
        return truncate_head_tail(task_input.strip(), max_chars, label="input truncated")
    if isinstance(task_input, Mapping):
        for key in ("question", "prompt", "query", "instruction", "input", "problem"):
            val = task_input.get(key)
            if isinstance(val, str) and val.strip():
                extras = {k: v for k, v in task_input.items() if k != key and v not in (None, "", [], {})}
                if not extras:
                    return truncate_head_tail(val.strip(), max_chars, label="input truncated")
                dumped = json.dumps(extras, ensure_ascii=False, sort_keys=True)
                return truncate_head_tail(f"{val.strip()}\nContext: {dumped}", max_chars, label="input truncated")
        return truncate_head_tail(
            json.dumps(dict(task_input), ensure_ascii=False, sort_keys=True),
            max_chars,
            label="input truncated",
        )
    return ""


def _extract_public_reference(feedback: Any) -> str | None:
    """Return an explicit reference answer only if Train public feedback provides one."""
    if not isinstance(feedback, Mapping):
        return None
    for key in _REFERENCE_ANSWER_KEYS:
        val = feedback.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, Sequence) and not isinstance(val, (bytes, bytearray)):
            for entry in val:
                if isinstance(entry, str) and entry.strip():
                    return entry.strip()
    return None


def _passes_threshold(score: float, *, direction: str, threshold: float | None, fallback_cutoff: float) -> bool:
    bound = float(threshold) if threshold is not None else fallback_cutoff
    if direction == "maximize":
        return score >= bound if threshold is not None else score > bound
    return score <= bound if threshold is not None else score < bound


def extract_bootstrap_demos(
    train_report: Mapping[str, Any],
    *,
    primary_metric: str,
    direction: str = "maximize",
    metric_threshold: float | None = None,
    max_demo_chars: int = 2000,
    task_inputs: Mapping[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract bootstrapped demos and optional public labeled demos from a Train report.

    Returns ``(bootstrapped_demos, labeled_demos)``.
    """
    items = train_report.get("items") or ()
    graded_records: list[tuple[float, dict[str, Any]]] = []
    labeled_demos: list[dict[str, Any]] = []

    for raw_item in items:
        if not isinstance(raw_item, Mapping):
            continue
        task_id = str(raw_item.get("task_id") or "")
        evidence = extract_train_item_evidence(raw_item)
        raw_public_input = raw_item.get("public_input")
        if raw_public_input in (None, "", [], {}) and task_inputs is not None:
            raw_public_input = task_inputs.get(task_id)
        query = _render_query(raw_public_input, str(evidence.get("task_prompt") or ""), max_demo_chars)
        if not query:
            continue

        public_ref = _extract_public_reference(evidence.get("feedback"))
        if public_ref:
            labeled_demos.append(
                {
                    "task_id": task_id,
                    "source": "labeled",
                    "input": query,
                    "output": truncate_head_tail(public_ref, max_demo_chars, label="output truncated"),
                    "score": None,
                }
            )

        if raw_item.get("status") != "graded":
            continue
        scores = raw_item.get("scores")
        if not isinstance(scores, Mapping):
            continue
        raw_score = scores.get(primary_metric)
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            continue
        answer = str(evidence.get("answer") or "").strip()
        if not answer:
            continue

        graded_records.append(
            (
                float(raw_score),
                {
                    "task_id": task_id,
                    "source": "bootstrapped",
                    "input": query,
                    "output": truncate_head_tail(answer, max_demo_chars, label="output truncated"),
                    "score": float(raw_score),
                },
            )
        )

    if not graded_records:
        return [], labeled_demos

    scores_only = [score for score, _ in graded_records]
    if direction == "maximize":
        fallback_cutoff = 0.0
    else:
        fallback_cutoff = 0.0 if any(s < 0.0 for s in scores_only) else max(scores_only)

    passing = [
        record
        for score, record in graded_records
        if _passes_threshold(score, direction=direction, threshold=metric_threshold, fallback_cutoff=fallback_cutoff)
    ]

    # Sort descending by score for maximize (ascending for minimize) while keeping
    # task order deterministic for ties.
    reverse = direction == "maximize"
    passing.sort(key=lambda rec: (float(rec.get("score") or 0.0), rec.get("task_id", "")), reverse=reverse)
    return passing, labeled_demos


def _combine_demos(
    bootstrapped: Sequence[dict[str, Any]],
    labeled: Sequence[dict[str, Any]],
    *,
    boot_k: int,
    max_labeled: int,
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for demo in bootstrapped[: max(0, boot_k)]:
        tid = str(demo.get("task_id") or "")
        selected.append(dict(demo))
        if tid:
            seen_ids.add(tid)
    if max_labeled > 0 and labeled:
        added = 0
        for demo in labeled:
            tid = str(demo.get("task_id") or "")
            if tid and tid in seen_ids:
                continue
            selected.append(dict(demo))
            if tid:
                seen_ids.add(tid)
            added += 1
            if added >= max_labeled:
                break
    return selected


def build_demo_candidate_sets(
    bootstrapped_pool: Sequence[dict[str, Any]],
    labeled_pool: Sequence[dict[str, Any]],
    *,
    num_candidate_sets: int,
    max_bootstrapped_demos: int,
    max_labeled_demos: int,
    rng: random.Random,
    include_non_bootstrapped: bool = True,
) -> list[list[dict[str, Any]]]:
    """Build ``num_candidate_sets`` few-shot demonstration candidate sets.

    Follows DSPy ``create_n_fewshot_demo_sets`` structure:
      - Set 0: zero-shot (empty list) when ``include_non_bootstrapped=True``.
      - Set 1: labeled-only (when public labeled demos exist and ``max_labeled_demos > 0``).
      - Next set: unshuffled bootstrapped + labeled demos up to configured caps.
      - Remaining sets: shuffled bootstrapped subsets with random size ``k in [1, max_bootstrapped_demos]``.
    """
    target_count = max(1, int(num_candidate_sets))
    zeroshot_only = max_bootstrapped_demos == 0 and max_labeled_demos == 0
    if zeroshot_only:
        return [[]]

    sets: list[list[dict[str, Any]]] = []

    if include_non_bootstrapped:
        sets.append([])

    has_labeled = include_non_bootstrapped and max_labeled_demos > 0 and bool(labeled_pool)
    if has_labeled and len(sets) < target_count:
        labeled_copy = list(labeled_pool)
        rng.shuffle(labeled_copy)
        sets.append([dict(item) for item in labeled_copy[:max_labeled_demos]])

    if len(sets) < target_count:
        unshuffled = _combine_demos(
            bootstrapped_pool,
            labeled_pool,
            boot_k=max_bootstrapped_demos,
            max_labeled=max_labeled_demos,
        )
        sets.append(unshuffled)

    while len(sets) < target_count:
        boot_copy = list(bootstrapped_pool)
        labeled_copy = list(labeled_pool)
        rng.shuffle(boot_copy)
        rng.shuffle(labeled_copy)
        if max_bootstrapped_demos > 0 and boot_copy:
            upper = min(max_bootstrapped_demos, len(boot_copy))
            boot_k = rng.randint(1, upper)
        else:
            boot_k = 0
        candidate_set = _combine_demos(
            boot_copy,
            labeled_copy,
            boot_k=boot_k,
            max_labeled=max_labeled_demos,
        )
        sets.append(candidate_set)

    return sets[:target_count]


def format_demo_list(demos: Sequence[Mapping[str, Any]], *, max_chars: int = 8000) -> str:
    """Format a sequence of demos as readable Markdown for prompts or proposer context."""
    if not demos:
        return ""
    blocks: list[str] = []
    for idx, demo in enumerate(demos, start=1):
        inp = str(demo.get("input") or "").strip()
        out = str(demo.get("output") or "").strip()
        blocks.append(f"### Example {idx}\n**Input:**\n{inp}\n\n**Output:**\n{out}")
    joined = "\n\n".join(blocks)
    return truncate_head_tail(joined, max_chars, label="demos truncated")


def strip_demo_block(prompt_text: str) -> str:
    """Remove any existing MIPROv2 demo marker block from a prompt file."""
    cleaned = _DEMO_BLOCK_RE.sub("", prompt_text)
    return cleaned.strip()


def compose_prompt_with_demos(
    instruction_text: str,
    demos: Sequence[Mapping[str, Any]],
    *,
    header: str = DEFAULT_DEMO_HEADER,
    max_chars: int = 12000,
) -> str:
    """Deterministically compose an instruction and optional few-shot demo set into a prompt file."""
    base = strip_demo_block(instruction_text).strip()
    if not demos:
        return base + "\n"
    rendered_demos = format_demo_list(demos, max_chars=max_chars)
    section = f"{DEFAULT_DEMO_START_MARKER}\n{header}\n\n{rendered_demos}\n{DEFAULT_DEMO_END_MARKER}"
    if not base:
        return section + "\n"
    return f"{base}\n\n{section}\n"
