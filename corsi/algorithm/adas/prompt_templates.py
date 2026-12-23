# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Clean-room Meta Agent prompts aligned with ADAS (Meta Agent Search, ICLR 2025)."""

from __future__ import annotations

import json
from typing import Any

SYSTEM_PROMPT = "You are a helpful assistant. Make sure to return a WELL-FORMED JSON object."

REFERENCE_PATTERNS_BLOCK = """\
# Classic Agentic Design Building Blocks (Inspiration Only)
You may draw inspiration from, recombine, or go beyond well-known agentic patterns in the literature:
- Chain-of-Thought (step-by-step intermediate reasoning before producing the final answer)
- Self-Consistency (generating diverse candidate reasoning paths and aggregating via voting or synthesis)
- Self-Refine / Reflexion (iterative critique and targeted revision of draft answers)
- Multi-Agent Debate (specialized roles proposing and critiquing answers across rounds)
- Step-Back Abstraction (deriving governing principles or sub-problems before solving)
- Quality-Diversity (exploring distinct reasoning approaches before final selection)
- Dynamic Role Assignment (routing or instantiating task-adapted specialist personas)
"""


def _example_schema(editable_paths: tuple[str, ...]) -> dict[str, Any]:
    sample_path = editable_paths[0] if editable_paths else "prompts/system.md"
    return {
        "thought": (
            "**Insights:** Lessons and stepping stones observed from the archive.\n"
            "**Overall Idea:** The core concept behind the next novel agentic system design.\n"
            "**Implementation:** Concrete step-by-step changes to the editable workspace files."
        ),
        "name": "Descriptive Name of Proposed Agent",
        "operations": [
            {
                "op": "write",
                "path": sample_path,
                "content": "# Complete updated content for this editable file",
            }
        ],
    }


def _format_workspace_files(
    visible_files: dict[str, str],
    editable_paths: tuple[str, ...],
    max_chars: int,
) -> str:
    editable_set = set(editable_paths)
    # Prioritize editable files first so large editable code is never crowded out by readonly files.
    ordered_paths = sorted(visible_files, key=lambda path: (0 if path in editable_set else 1, path))
    sections: list[str] = []
    used = 0
    for path in ordered_paths:
        access = "editable" if path in editable_set else "readonly"
        content = visible_files.get(path, "")
        block = f"### File: `{path}` ({access})\n```\n{content}\n```"
        remaining = max_chars - used
        if remaining <= 0:
            sections.append("... [remaining workspace files omitted due to budget]")
            break
        if len(block) > remaining:
            block = block[:remaining] + "\n... [truncated]\n```"
        sections.append(block)
        used += len(block)
    return "\n\n".join(sections) if sections else "(no visible workspace files)"


def build_initial_prompt(
    *,
    objective: str,
    domain_description: str,
    example_tasks: list[str],
    visible_files: dict[str, str],
    editable_paths: tuple[str, ...],
    archive_json: str,
    include_reference_patterns: bool,
    primary_metric: str,
    direction: str,
    max_workspace_chars: int,
    edit_budget: int | None = None,
) -> str:
    """Build the ADAS Meta Agent initial proposal prompt conditioned on the growing archive."""
    domain_text = domain_description or objective
    direction_hint = "maximize" if direction == "maximize" else "minimize"

    sections = [
        "# Overview",
        (
            "You are an expert machine learning researcher designing novel agentic systems. "
            "Your objective is to invent and combine building blocks—such as prompts, roles, "
            "verification loops, tool-use patterns, and multi-step control flows—to solve complex tasks. "
            f"Your goal is to design an optimal agent performing well on: {domain_text}"
        ),
    ]

    if example_tasks:
        sections.append("## Example Public Task(s) from the Domain")
        for index, task_text in enumerate(example_tasks, start=1):
            sections.append(f"### Example {index}\n{task_text}")

    sections.extend(
        [
            "# Current Framework and Workspace Files",
            (
                "Only paths marked `(editable)` may be modified; `(readonly)` files provide context "
                "and runtime contracts that your implementation must preserve."
            ),
            _format_workspace_files(visible_files, editable_paths, max_workspace_chars),
        ]
    )

    if include_reference_patterns:
        sections.append(REFERENCE_PATTERNS_BLOCK.strip())

    sections.extend(
        [
            "# Discovered Architecture Archive",
            "Here is the archive of previously evaluated agent architectures:",
            archive_json,
            (
                f"Each entry's `fitness` reports the Bootstrap Confidence Interval and Median of the "
                f"`{primary_metric}` metric on the Train evaluation set. "
                f"Your GOAL is to {direction_hint} `fitness`."
            ),
            "# Output Instruction and Example",
            (
                'Return a single WELL-FORMED JSON object with keys `"thought"`, `"name"`, and `"operations"`. '
                'In `"thought"`, explicitly structure three sections: `**Insights:**` (lessons from the archive), '
                "`**Overall Idea:**` (conceptual design of the next interesting agent), and `**Implementation:**` "
                '(concrete step-by-step plan). `"name"` gives a concise name for the proposed architecture. '
                '`"operations"` is an ordered list of UTF-8 file edits applied to the base workspace:\n'
                '- `{"op": "write", "path": "<editable_path>", "content": "<complete file text>"}` '
                "(use for complete rewrites when writing the entire file cleanly)\n"
                '- `{"op": "replace", "path": "<editable_path>", "old_text": "<exact unique match>", '
                '"new_text": "<replacement>"}` (preferred for targeted edits on large source files)\n'
                '- `{"op": "delete", "path": "<editable_path>"}`'
            ),
        ]
    )
    if edit_budget is not None:
        sections.append(f"Keep the total number of file operations <= {edit_budget}.")
    if len(editable_paths) == 1:
        sections.append(
            f'Because only one editable file (`{editable_paths[0]}`) is in Scope, you may also supply '
            f'a `"code"` string containing its full updated content (or `"operations"`).'
        )

    sections.extend(
        [
            "Example output JSON:",
            json.dumps(_example_schema(editable_paths), ensure_ascii=False, indent=2),
            "## Common Implementation Mistakes to Avoid",
            (
                "1. Preserve every required runtime entry point, signature, and interface contract shown in the "
                "workspace files (e.g., do not break async/sync signatures, return payload keys, or tool schemas).\n"
                "2. Never leave placeholder comments, partial snippets, syntax errors, or undefined helper names; "
                "every edited file must be complete and executable.\n"
                "3. Never return diagnostic error strings as final task answers or print noisy debug output into "
                "the answer channel; always return the best valid task answer achievable.\n"
                "4. Never attempt to edit `(readonly)` or out-of-scope paths, and never hardcode benchmark task "
                "answers or task IDs—every improvement must be general and reusable."
            ),
            "# Your Task",
            (
                "You are deeply familiar with prompting techniques and agentic system literature. "
                f"Your goal is to {direction_hint} `fitness` by proposing an interestingly new agent architecture.\n"
                "Carefully analyze the archive to extract insights, lessons, and stepping stones.\n"
                "Be creative and draw inspiration from agent papers and related research areas.\n"
                "Propose the next genuinely novel, well-engineered agentic system design.\n"
                "THINK OUTSIDE THE BOX."
            ),
        ]
    )
    return "\n\n".join(sections)


def build_reflection_1_prompt(previous_agent: dict[str, Any] | None) -> str:
    """Build ADAS Self-Reflection Round 1 prompt (Interestingness, Mistakes, Improvement)."""
    prefix = ""
    if previous_agent is not None:
        prefix = (
            "Here is the previous agent architecture tried in the archive:\n"
            + json.dumps(previous_agent, ensure_ascii=False)
            + "\n\n"
        )
    return (
        f"{prefix}"
        "Carefully review your proposed new architecture and reflect on the following three points:\n\n"
        "1. **Interestingness**: Evaluate whether your proposed architecture is genuinely novel and interesting "
        "compared to existing entries in the archive. Compare your actual implementation differences carefully. "
        "If it is too incremental or repetitive, propose a meaningfully different architecture. "
        "USE CRITICAL THINKING!\n\n"
        "2. **Implementation Mistakes**: Inspect every line of your edits for syntax bugs, broken imports, "
        "mismatched interfaces, invalid Scope paths, or logical flaws. Re-check the "
        '"## Common Implementation Mistakes to Avoid" section and fix every issue you find.\n\n'
        "3. **Improvement**: Observe carefully whether the implementation is actually doing what it is supposed to do. "
        "Identify concrete refinements to make the implementation cleaner, stronger, and free of redundant steps "
        "without diluting the core architectural idea. Try to avoid making the implementation too similar to the "
        "previous agent—except when proposing a meaningfully different architecture because the current one is not "
        "interesting.\n\n"
        "Return a WELL-FORMED JSON object with keys:\n"
        '- `"reflection"`: Your critical assessment of interestingness, implementation mistakes, and improvements.\n'
        '- `"thought"`: Revised proposal reasoning using the same structured format.\n'
        '- `"name"`: Name for the revised or new architecture (avoid generic words like "new" or "improved").\n'
        '- `"operations"`: Complete, corrected ordered list of file operations (or `"code"` if single editable file) '
        "actually implementing all fixes and improvements."
    )


def build_reflection_2_prompt() -> str:
    """Build ADAS Self-Reflection Round 2 prompt (final verification against common mistakes)."""
    return (
        'Re-verify your revised implementation against every item in "## Common Implementation Mistakes to Avoid". '
        "Check interface compatibility, edge cases, Scope boundaries, and completeness.\n"
        "Return a WELL-FORMED JSON object with:\n"
        '- `"reflection"`: Your updated verification notes.\n'
        '- `"thought"`: Repeat your previous `"thought"`.\n'
        '- `"name"`: Repeat your previous `"name"`.\n'
        '- `"operations"`: The final verified ordered list of file operations (or `"code"` if single editable file).'
    )


def build_debug_prompt(error_message: str) -> str:
    """Build ADAS runtime/evaluation error self-reflection prompt."""
    return (
        f"Error during evaluation:\n{error_message}\n\n"
        "Carefully analyze what went wrong in your latest implementation. Using insights from previous attempts, "
        "debug and fix the implementation so that it faithfully executes the same architectural idea.\n"
        "Return a WELL-FORMED JSON object repeating your previous `\"thought\"` and `\"name\"`, putting your "
        'debugging analysis in `"debug_thought"`, and providing the fixed implementation in `"operations"` '
        '(or `"code"` if single editable file).'
    )
