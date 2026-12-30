# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prompt templates for MIPROv2 GroundedProposer and DatasetSummaryGenerator.

Clean-room CO-RSI implementation faithful to DSPy MIPROv2 prompt protocols:
  - ``dspy/propose/dataset_summary_generator.py`` (DatasetDescriptor,
    DatasetDescriptorWithPriorObservations, ObservationSummarizer)
  - ``dspy/propose/grounded_proposer.py`` (TIPS, DescribeProgram,
    GenerateSingleModuleInstruction)
  - ``dspy/propose/utils.py`` (strip_prefix)
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

# Prompting diversity heuristics applied when sampling candidate instructions.
TIPS: dict[str, str] = {
    "none": "",
    "creative": "Explore an original, unconventional angle when drafting the candidate instruction.",
    "simple": "Favor direct, compact phrasing without unnecessary verbosity.",
    "description": "Write a detailed, thorough instruction that spells out requirements clearly.",
    "high_stakes": "Frame the task with strong urgency and accountability so the solver treats accuracy as critical.",
    "persona": "Assign a domain-appropriate expert persona at the start of the instruction to anchor tone and rigor.",
}

TIP_NAMES: tuple[str, ...] = tuple(TIPS.keys())

_PREFIX_RE = re.compile(r"^[\*\s]*((?:[\w'\-]+\s+){0,4}[\w'\-]+):\s*")
_CODE_FENCE_RE = re.compile(r"^```(?:markdown|md|text)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)


def strip_instruction_prefix(text: str) -> str:
    """Clean leading labels (e.g. ``Proposed Instruction:``), quotes, and fences."""
    cleaned = text.strip()
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match is not None:
        cleaned = fence_match.group(1).strip()
    cleaned = _PREFIX_RE.sub("", cleaned).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned


def build_dataset_descriptor_messages(
    examples_text: str,
    prior_observations: Sequence[str],
) -> list[dict[str, str]]:
    """Build messages for one batch observation pass of DatasetSummaryGenerator."""
    if not prior_observations:
        system = (
            "Given several examples from a dataset, write concise observations about the dataset's "
            "structure, task type, input patterns, and key challenges. These observations will guide "
            "prompt engineering for an LM system solving this dataset."
        )
        user = (
            f"Examples:\n{examples_text}\n\n"
            "Write concise, informative observations about this dataset."
        )
    else:
        system = (
            "Given several new examples from a dataset and observations already made from earlier batches, "
            "write ONLY new, non-redundant observations about the dataset. If there is nothing meaningfully "
            "new to add beyond the prior observations, reply with the single word: COMPLETE"
        )
        prior_block = "\n".join(f"- {obs}" for obs in prior_observations)
        user = (
            f"Prior Observations:\n{prior_block}\n\n"
            f"New Examples:\n{examples_text}\n\n"
            "Provide only new observations, or reply COMPLETE if prior observations already cover these examples."
        )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def build_observation_summarizer_messages(observations: Sequence[str]) -> list[dict[str, str]]:
    """Build messages for ObservationSummarizer condensing observations into 2-3 sentences."""
    system = (
        "Given a series of observations made about a dataset, synthesize them into a brief, "
        "coherent 2-3 sentence summary highlighting the core task, input characteristics, "
        "and reasoning requirements."
    )
    obs_block = "\n".join(f"- {obs}" for obs in observations)
    user = f"Observations:\n{obs_block}\n\nWrite a concise 2-3 sentence summary of this dataset."
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def build_program_description_messages(
    prompt_files: Mapping[str, str],
    demos_text: str,
) -> list[dict[str, str]]:
    """Build messages for program-aware summarization of editable prompt file(s)."""
    system = (
        "Below are the current prompt file(s) used by an LM agent solving a task, along with "
        "optional sample task demonstrations. Summarize in 2-4 sentences what this agent program "
        "is trying to accomplish and the role of its prompt instructions."
    )
    file_blocks = [
        f"File: {path}\n---\n{content.strip()}\n---"
        for path, content in sorted(prompt_files.items())
    ]
    sections = ["Prompt Files:\n" + "\n\n".join(file_blocks)]
    if demos_text.strip():
        sections.append(f"Sample Task Demonstrations:\n{demos_text.strip()}")
    sections.append("Summarize the program's goal and instruction role in 2-4 concise sentences.")
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(sections)},
    ]


def build_instruction_proposal_messages(
    *,
    basic_instruction: str,
    target_path: str,
    dataset_summary: str = "",
    program_summary: str = "",
    task_demos_text: str = "",
    tip_text: str = "",
    prior_candidates: Sequence[str] = (),
) -> list[dict[str, str]]:
    """Build messages for GenerateSingleModuleInstruction in GroundedProposer."""
    system = (
        "Use the information below to learn about a task that we are trying to solve using "
        "calls to an LM, then generate a new instruction that will be used to prompt the Language "
        "Model to better solve the task.\n"
        "Output ONLY the proposed instruction text itself (do not include few-shot examples, "
        "evaluation scores, or meta-commentary)."
    )
    sections: list[str] = []
    if dataset_summary.strip():
        sections.append(f"Dataset Description:\n{dataset_summary.strip()}")
    if program_summary.strip():
        sections.append(f"Program Description:\n{program_summary.strip()}")
    if task_demos_text.strip():
        sections.append(
            "Task Input/Output Demonstrations (for grounding only; do NOT copy these examples "
            f"verbatim into the instruction):\n{task_demos_text.strip()}"
        )
    sections.append(f"Target Prompt File: {target_path}\nBasic Instruction:\n{basic_instruction.strip()}")
    if prior_candidates:
        numbered = "\n".join(f"{idx + 1}. {cand.strip()[:300]}" for idx, cand in enumerate(prior_candidates[-6:]))
        sections.append(
            "Previously Proposed Instructions (produce a genuinely distinct alternative):\n" + numbered
        )
    if tip_text.strip():
        sections.append(f"Tip for creating an effective instruction:\n{tip_text.strip()}")
    sections.append("Proposed Instruction:")
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n\n".join(sections)},
    ]
