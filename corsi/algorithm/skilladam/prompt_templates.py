# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prompt builders and structured response parsers for SkillAdam.

Clean-room CO-RSI implementation faithful to upstream SkillAdam prompts:
  - ``skilladam/core/prompts/stage0_system_prompt.md``
  - ``skilladam/core/prompts/iteration_system_prompt.md``
  - ``skilladam/core/prompts/momentum_update_system.md``
  - ``skilladam/core/prompts/skill_writing_policy.md``
  - ``skilladam/core/edit_budget.py`` (``build_budget_section``)
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

_CODE_FENCE_RE = re.compile(r"^```(?:json|diff|markdown|md)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)

SKILL_WRITING_POLICY = (
    "Follow these skill authoring rules:\n"
    "1. Metadata contract: `name` in lowercase-hyphenated gerund form (<=64 chars), `description` in "
    "third person stating what the skill does and when to use it (1 line, <=1024 chars), and `when_to_use` "
    "with >=2 concrete, falsifiable conditions checkable from the user's request alone.\n"
    "2. SKILL.md body: focus on clear, actionable execution steps, verification checks, and error avoidance. "
    "Keep wording concise (<500 lines), use bracket placeholders instead of concrete case answers, and prefer "
    "conditional branching on input signals over rigid STOP/refusal gates.\n"
    "3. Base system prompt is authoritative: never contradict or override it; only add reusable domain patterns, "
    "verification checks, and failure prevention it lacks."
)


def strip_code_fence(raw_text: str) -> str:
    cleaned = raw_text.strip()
    match = _CODE_FENCE_RE.match(cleaned)
    return match.group(1).strip() if match is not None else cleaned


def build_budget_section(current_budget: int | None) -> str:
    """Render the Adam variance-driven edit budget section (mirrors ``edit_budget.py``)."""
    if current_budget is None:
        return ""
    return (
        "\n\n## Edit Budget for This Iteration\n\n"
        f"If a patch is warranted, include at most **{int(current_budget)} edits** "
        "(hunks in unified diff). Returning an empty patch remains valid when "
        "no recurring pattern justifies a change."
    )


def _format_trajectories_block(trajectories: Sequence[Mapping[str, Any]]) -> str:
    blocks: list[str] = []
    for idx, traj in enumerate(trajectories, start=1):
        case_id = str(traj.get("case_id") or f"case-{idx}")
        md = str(traj.get("markdown") or "").strip()
        blocks.append(f"## Trajectory {idx}: {case_id}\n\n{md}")
    return "\n\n---\n\n".join(blocks) if blocks else "(no trajectories)"


def _format_taxonomy_section(failure_types: Sequence[str]) -> str:
    if not failure_types:
        return ""
    items = ", ".join(f"`{name}`" for name in failure_types)
    return (
        "\n## Failure Type Taxonomy\n\n"
        f"Classify recurring problems using one of: {items}.\n"
    )


def build_stage0_messages(
    *,
    trajectories: Sequence[Mapping[str, Any]],
    vendor_prompt: str,
    metric_interpretation: str,
    domain_info: str = "",
    expected_sections: Sequence[str] = ("Workflow", "Error Avoidance"),
    max_words: int | None = 300,
    previous_error: str = "",
    skill_name: str = "",
) -> list[dict[str, str]]:
    """Build Stage 0 cold-start skill authoring messages."""
    word_clause = f"under {max_words} words" if max_words is not None else "concise"
    sections_list = ", ".join(f"**{sec}**" for sec in expected_sections)
    name_rule = (
        f'- `"metadata_json"`: `{{"name": "{skill_name}", "description": "...", "when_to_use": ["...", "..."]}}` '
        f'(use exact directory name `"{skill_name}"` for `"name"`)\n'
        if skill_name
        else '- `"metadata_json"`: `{"name": "...", "description": "...", "when_to_use": ["...", "..."]}`\n'
    )
    system = (
        "You are an expert in authoring reusable execution skills for AI agents.\n\n"
        "## Task\n"
        f"Analyze the {len(trajectories)} real execution trajectories below to identify recurring behavioral "
        "patterns, then synthesize a single concise, reusable execution skill.\n\n"
        "## Skill Requirements\n"
        f"- **Abstract & High-level**: Capture recurring decision strategies, never copy case answers or IDs.\n"
        f"- **Short**: Keep `skill_body_md` {word_clause} with required sections: {sections_list}.\n"
        "- **No frontmatter inside `skill_body_md`**: Put metadata strictly inside `metadata_json`.\n\n"
        f"## Base System Prompt\n```\n{vendor_prompt.strip()}\n```\n\n"
        f"## Evaluation Metrics\n{metric_interpretation.strip()}\n\n"
        f"## Skill Writing Policy\n{SKILL_WRITING_POLICY}\n\n"
        "## Output Format\n"
        "Return ONLY one valid JSON object (no prose outside JSON, no extra keys) with exactly:\n"
        f"{name_rule}"
        '- `"skill_body_md"`: Markdown body containing the required section headings.'
    )
    user_parts: list[str] = []
    if domain_info.strip():
        user_parts.append(f"# Domain Context\n\n{domain_info.strip()}")
    user_parts.append("# Baseline Execution Trajectories\n\n" + _format_trajectories_block(trajectories))
    if previous_error.strip():
        user_parts.append(
            "# Previous Draft Validation Error (fix strictly in this retry)\n\n" + previous_error.strip()
        )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


def build_iteration_messages(
    *,
    current_skill: str,
    skill_path: str,
    trajectories: Sequence[Mapping[str, Any]],
    momentum_memory_md: str,
    vendor_prompt: str,
    metric_interpretation: str,
    failure_types: Sequence[str] = (),
    optimizer_history: Sequence[Mapping[str, Any]] = (),
    edit_budget: int | None = None,
    previous_patch_error: str = "",
) -> list[dict[str, str]]:
    """Build full SkillAdam iteration refinement messages (mirrors ``iteration_system_prompt.md``)."""
    taxonomy_block = _format_taxonomy_section(failure_types)
    system = (
        "You are a skill refinement agent. You iteratively improve an execution skill for an AI agent "
        "by analyzing batches of real execution trajectories and producing targeted unified diff patches.\n\n"
        "## How to Analyze\n"
        "1. **Failed trajectories**: Separate root causes from cascading consequences. Trace each failure "
        "to a specific agent decision (missing step, wrong choice, or unchecked intermediate result), citing "
        "trajectory numbers. Distinguish missing guidance from compliance/disobedience issues.\n"
        "2. **Successful trajectories**: Capture effective recurring patterns not yet in the skill without "
        "forcing unnecessary additions.\n"
        "3. **Iteration history tags**: Interpret `[addressed=yes/no, gate=accepted/rejected]` in Optimization "
        "Memory:\n"
        "   - `[addressed=yes, gate=accepted]`: problem solved; check for disobedience if it recurs.\n"
        "   - `[addressed=yes, gate=rejected]`: direction may still be valid if failure recurs.\n"
        "   - `[addressed=no, gate=rejected]`: prior patch missed root cause; switch approach.\n"
        "   - `[addressed=no, gate=accepted]`: problem remains open for a targeted fix.\n\n"
        "## Patch Principles\n"
        "- **Evidence-driven**: Ground every change in observed trajectories.\n"
        "- **Remove what harms**: Delete or revise rules that cause errors.\n"
        "- **Resist inflation**: Keep rules general and compact; never encode case-specific answers.\n"
        "- **Empty patch is valid**: Return `\"\"` when no recurring pattern justifies an edit.\n\n"
        f"## Base System Prompt (Authoritative)\n```\n{vendor_prompt.strip()}\n```\n\n"
        f"## Evaluation Metrics\n{metric_interpretation.strip()}\n\n"
        f"## Skill Writing Policy\n{SKILL_WRITING_POLICY}\n"
        f"{taxonomy_block}\n"
        "## Output Format\n"
        "Return ONLY one JSON object with exactly two top-level string keys: `\"reasoning\"` and `\"patch\"`.\n"
        "- `\"reasoning\"`: Concise analysis citing trajectory numbers, recurring patterns, and planned edit.\n"
        f"- `\"patch\"`: Unified diff against Current Skill (`--- a/{skill_path}` / `+++ b/{skill_path}` or "
        "`--- a/SKILL.md` / `+++ b/SKILL.md`), with 2-3 unchanged context lines per hunk, or `\"\"` if no change."
    )

    user_parts = [
        f"# Current Skill (`{skill_path}`)\n\n{current_skill.strip()}",
        "# Ordered Condensed Training Trajectories\n\n" + _format_trajectories_block(trajectories),
        "# Optimization Memory\n\n" + (momentum_memory_md.strip() or "No problems tracked yet."),
    ]
    if optimizer_history:
        hist_lines: list[str] = []
        for entry in optimizer_history:
            step = entry.get("step")
            verdict_tag = "accepted" if entry.get("accepted") else "rejected"
            gains = entry.get("gains") or {}
            reasoning_snippet = str(entry.get("reasoning") or "").strip()[:400]
            hist_lines.append(f"- **Iter {step}** [{verdict_tag}, gains={gains}]: {reasoning_snippet}")
        user_parts.append("# Recent Iteration History\n\n" + "\n".join(hist_lines))

    user_parts.append("# Previous Patch Error\n\n" + (previous_patch_error.strip() or "(none)"))
    user_prompt = "\n\n".join(user_parts) + build_budget_section(edit_budget)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user_prompt},
    ]


def parse_iteration_generation(raw_text: str) -> tuple[str, str]:
    """Parse ``{"reasoning": str, "patch": str}`` JSON (with raw-diff graceful fallback)."""
    cleaned = strip_code_fence(raw_text)
    if not cleaned:
        return "", ""
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError:
        # Graceful compatibility if a model emits a bare unified diff directly.
        if "--- " in cleaned and "+++ " in cleaned and "@@" in cleaned:
            return "(raw unified diff)", cleaned
        raise ValueError("Iteration response must be a JSON object with keys 'reasoning' and 'patch'") from None

    if not isinstance(payload, Mapping):
        raise ValueError("Iteration response must be a JSON object")
    if "patch" not in payload:
        raise ValueError("Iteration JSON must contain key 'patch'")
    reasoning = str(payload.get("reasoning") or "").strip()
    patch_val = payload.get("patch")
    if not isinstance(patch_val, str):
        raise ValueError("Iteration JSON 'patch' must be a string")
    return reasoning, patch_val


def build_momentum_messages(
    *,
    current_skill: str,
    tracker_state_text: str,
    trajectories: Sequence[Mapping[str, Any]],
    proposed_patch: str,
    proposal_reasoning: str,
    accepted: bool,
    gains: Mapping[str, Any],
    vendor_prompt: str,
    metric_interpretation: str,
    failure_types: Sequence[str] = (),
) -> list[dict[str, str]]:
    """Build full 5-step Momentum Update Agent messages (mirrors ``momentum_update_system.md``)."""
    taxonomy_block = _format_taxonomy_section(failure_types)
    system = (
        "You analyze AI agent execution trajectories to maintain a structured optimization problem tracker.\n"
        "Execute the 5-step SkillAdam Momentum procedure and return ONLY a JSON array of action objects.\n\n"
        "## Procedure\n"
        "1. **Scan trajectories (`report_problem`)**: For each concrete agent problem observed, emit "
        "`{\"action\": \"report_problem\", \"label\": \"lowercase-hyphenated\", \"description\": \"...\", "
        "\"evidence\": \"...\", \"failure_type\": \"...\", \"inherited_from_iteration\": true|false}`. "
        "Reuse existing labels when the same problem recurs.\n"
        "2. **Check resolution (`resolve_problem` / `reopen_problem`)**: Resolve an OPEN problem ONLY when "
        "this batch triggers the scenario AND the agent handles it correctly (`{\"action\": \"resolve_problem\", "
        "\"label\": \"...\", \"evidence\": \"...\"}`). Reopen a RESOLVED problem if it reappears.\n"
        "3. **Assess patch (`record_attempt`)**: If the proposed patch is nonempty, for each targeted problem "
        "emit `{\"action\": \"record_attempt\", \"label\": \"...\", \"approach\": \"...\", "
        "\"problem_addressed\": true|false}`.\n"
        "4. **Detect skill-entry disobedience (`report_disobedience`)**: For OPEN problems that already have "
        "a prior attempt with `problem_addressed=true` AND `gate_accepted=true`, if current trajectories still "
        "violate that existing accepted rule, emit `{\"action\": \"report_disobedience\", \"label\": \"...\", "
        "\"violations\": [\"Trajectory [i]: ...\"]}` (in addition to `report_problem`).\n"
        "5. **Maintain concrete examples fact-state (`set_examples_state`)**: For those same addressed-accepted "
        "OPEN problems, inspect Current Skill and emit `{\"action\": \"set_examples_state\", \"label\": \"...\", "
        "\"examples_present\": true|false, \"evidence\": \"...\"}`.\n\n"
        f"## Base System Prompt\n```\n{vendor_prompt.strip()}\n```\n\n"
        f"## Evaluation Metrics\n{metric_interpretation.strip()}\n"
        f"{taxonomy_block}\n"
        "## Output Format\n"
        "Return ONLY a JSON array `[]` of action objects (no prose outside JSON)."
    )

    patch_block = (
        f"# Proposed Patch\n\n```diff\n{proposed_patch.strip()}\n```"
        if proposed_patch.strip()
        else "# Proposed Patch\n\n(empty)"
    )
    gains_json = json.dumps(dict(gains), sort_keys=True)
    user_parts = [
        f"# Current Skill\n\n{current_skill.strip()}",
        f"# Existing Problem Tracker\n\n{tracker_state_text.strip() or 'No problems tracked yet.'}",
        "# Batch Trajectories\n\n" + _format_trajectories_block(trajectories),
        f"# Proposed Patch Reasoning\n\n{proposal_reasoning.strip() or '(none)'}",
        patch_block,
        f"# Validation Gate Result\n\n- Accepted: {accepted}\n- Metric Gains: {gains_json}",
    ]
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]
