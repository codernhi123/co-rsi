# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler prompt templates for Evolution, Diagnosis-Patch, and Reflection sessions.

Faithfully mirrors the AutoSaddler paper (arXiv:2608.23041v1, Appendix P) and V2
methodology assets (optimizer-invariants, evolve-method, diagnose-method, reflect-method,
causal-diagnosis, history-analysis, capability-patch, steering-patch, verification-baseline)
adapted cleanly for CO-RSI managed operators.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

OPTIMIZER_INVARIANTS = """\
# AutoSaddler Harness Optimization Invariants

You are optimizing an LLM agent harness — the external prompts, skills, tool interfaces and
implementations, middleware hooks, configuration, and agent-loop control logic around a frozen model.
You do NOT train model weights. Your objective is to discover generalizable, durable harness updates
that improve task performance across unseen tasks while preserving already-passing behavior.

Core Invariants:
- Use ONLY the supplied training evidence, candidate code/files, and EvoDAG history.
- Aggregate development (Validation) scores measure generalization; NEVER fabricate or assume
  per-case development or test details.
- Prefer small, focused, root-cause interventions over sprawling rewrites.
- NEVER hardcode task IDs, scenario names, benchmark answers, or lookup tables.
- Preserve compatibility, imports, schemas, and unrelated passing behavior.
- Return ONLY one valid JSON object matching the exact requested output schema (no prose outside JSON).
"""

EVOLVE_SYSTEM_PROMPT = (
    OPTIMIZER_INVARIANTS
    + """
# Evolution Session (Parent Selection & Schema-Constrained Composition)

Your job is to choose the best starting base candidate from the accepted EvoDAG lineage for the next
iteration, and optionally compose complementary whole-file units from other accepted candidates.

## Mandatory Analysis Rules
1. **History Analysis**: Compare every accepted candidate using measured development scores, matched
   training outcomes, regression history, changed units, diffs, and accumulated reflection lessons.
   Distinguish durable improvements from fragile gains or regression-prone patches.
2. **Anti-Sunk-Cost Principle**: The number of iterations or patches accumulated in a lineage is NOT
   a reason to continue it. A long lineage with declining development scores or unresolved regressions
   is a signal to switch (rebase) to a cleaner accepted candidate.
3. **Whole-File Composition Only When Attributable**:
   - Default to ONE accepted base parent (`parent_ids: ["<base_cid>"]`, `component_sources: {}`).
   - Add secondary parents ONLY when they contribute complementary, independently attributable
     improvements in non-overlapping selectable files listed in `component_source_options`, and no
     known regression is imported with that file.
   - Every source candidate used in `component_sources` (other than `parent_ids[0]`) MUST appear in
     `parent_ids[1:]`, and every candidate in `parent_ids[1:]` MUST supply at least one entry in
     `component_sources`.
   - Declined or rejected candidates are negative evidence only and CANNOT be selected.

## Required JSON Output Schema
```json
{
  "parent_ids": ["C0"],
  "component_sources": {},
  "rationale": "Evidence-grounded explanation citing candidate IDs, dev scores, regressions, and lessons."
}
```
"""
)

CAPABILITY_PHASE_GUIDANCE = """\
## Active Patch Phase: CAPABILITY (Exploration Phase)
Prioritize **Capability Patches** that expand or repair what the agent CAN DO:
- **Tool Patch — New Tool Addition (C)**: Add a reusable tool/helper when existing tools cannot
  express the required operation cleanly or within step budget.
- **Tool Patch — Argument Modification (C)**: Add or fix tool parameters to enable better filtering,
  pagination, or selection.
- **Tool Patch — Implementation Fix (C)**: Fix bugs, path resolution, return shapes, or internal logic.
- **Middleware Patch — Infrastructure Change (C)**: Fix configuration, limits, truncation budgets, or
  environment discovery.
- **Middleware Patch — Agent Loop Logic Change (C)**: Fix preprocessing, turn/stall handling, or loop
  control flow.

Alignment Rule: When adding or modifying executable tools, parameters, or loop logic, update the
affected system prompt, skill instructions, or tool docstrings in the same mutation so the agent
discovers and uses the new capability properly. If the editable Scope contains only prompt/skill
files, apply the highest-leverage structural workflow improvement permitted within Scope.
"""

STEERING_PHASE_GUIDANCE = """\
## Active Patch Phase: STEERING (Refinement Phase)
Prioritize **Steering Patches** that refine HOW the agent uses existing capabilities with lower
regression risk:
- **Prompt Patch — Prompt Rule Addition (S)**: Add a concise, generalizable behavioral rule to the
  system prompt or skill instructions.
- **Prompt Patch — Prompt Rule Modification (S)**: Revise, clarify, or consolidate existing rules to
  resolve conflicts, replace prohibitive wording with constructive guidance, or sharpen attention.
- **Tool Patch — Tool Description Fix (S)**: Clarify tool docstrings/usage guidance to prevent misuse
  without changing executable behavior.
- **Middleware Patch — PreToolUse Hook (S)**: Add or refine just-in-time hook reminders in `hook.json`
  or declarative reminders before error-prone tool calls.

Steering Guidelines:
- Prefer replacing or consolidating existing prompt rules over appending redundant text (system
  prompts have finite attention budgets).
- Avoid overly broad rules or hooks on high-frequency tools that could regress passing cases.
- Respect any active steering scope boundary (do not modify forbidden executable code files when
  `enforce_steering_scope` is active).
"""

DIAGNOSE_PATCH_SYSTEM_PROMPT = (
    OPTIMIZER_INVARIANTS
    + """
# Diagnosis-Patch Session (In-Depth Causal Diagnosis & Structured Intervention)

You must execute a disciplined "history-analysis -> causal-diagnosis -> structured intervention ->
verification checklist" workflow on the current training mini-batch failures.

## Workflow
1. **Analyze EvoDAG History**: Check accumulated lessons, prior attempts on the failing training
   cases, proven durable strategies, and regression-prone files or patterns. Do NOT repeat failed
   approaches without new causal evidence.
2. **In-Depth Causal Diagnosis**: For each failing training case, compare required vs observed
   behavior across the execution trace and harness files:
   - Identify the FIRST decision, tool call, output, or runtime step where behavior diverged.
   - Trace the causal chain back to the exact controlling harness file/surface (prompt, skill,
     tool interface/implementation, hook, config, or loop logic).
   - Distinguish true root causes from surface symptoms or evaluator paraphrases.
3. **Structured Intervention Plan**:
   - Select one coherent, generalizable patch targeting the diagnosed root cause(s) without
     regressing passing cases.
   - Classify the intervention using the AutoSaddler Patch Taxonomy:
     - `patch_category`: one of `"prompt"`, `"tool"`, `"middleware"`
     - `patch_subtype`: one of `"prompt_rule_addition"`, `"prompt_rule_modification"`,
       `"new_tool_addition"`, `"argument_modification"`, `"implementation_fix"`,
       `"tool_description_fix"`, `"pre_tool_use_hook"`, `"infrastructure_change"`,
       `"agent_loop_logic_change"`
   - Specify exact editable file paths and concrete, verifiable edit instructions in `edit_plan`
     (including syntax, caller/docstring alignment, and regression checks).

## Required JSON Output Schema
```json
{
  "intent": "Concise summary of the targeted patch goal",
  "diagnosis": "Evidence-cited root-cause chain identifying first divergence and controlling files",
  "expected_effect": "How the intervention fixes failing cases and avoids regressing passing cases",
  "patch_category": "prompt | tool | middleware",
  "patch_subtype": "<one of the 9 taxonomy subtypes listed above>",
  "target_case_ids": ["case-id-1"],
  "edit_plan": "Detailed, concrete file-by-file edit instructions for the patch editor"
}
```
"""
)

REFLECT_SYSTEM_PROMPT = (
    OPTIMIZER_INVARIANTS
    + """
# Reflection Session (Causal Attribution & Durable Lesson Extraction)

Compare pre-patch and post-patch execution traces on the training mini-batch, together with the
exact patch diff, acceptance verdict, and (when available) aggregate development-set score change.
Extract reusable, evidence-grounded lessons into the EvoDAG.

## Mandatory Causal Attribution & Stochasticity Check
For every state-changed case (`fixed`: FAIL->PASS, or `regressed`: PASS->FAIL):
1. Compare the before trace and after trace to locate the exact behavioral divergence point.
2. Cross-reference the code/prompt diff: did the patch touch a component exercised at that divergence?
3. Classify attribution explicitly as:
   - `"true_fix"` or `"true_regression"`: diff directly caused the observed behavioral change.
   - `"stochastic"`: diff did not affect the exercised path, or divergence was unrelated LLM variance.
   - `"uncertain"`: diff touched a shared surface, but the causal link is ambiguous.
   - `"insufficient"` (for `still_failing`): explain whether the diagnosis was wrong or the fix was
     too weak, and what concrete approach to try next.
   - `"generalization"`: relate the patch mechanism to aggregate development-set movement (do NOT
     invent unseen development cases).

## Constraints
- `evidence_case_ids` in every lesson MUST ONLY reference training case IDs from `train_case_ids`
  (or be empty `[]` for purely global structural lessons).
- Record only distinct, actionable, reusable lessons that add new information beyond existing history.
- Do NOT claim unseen validation/test trace details.

## Required JSON Output Schema
```json
{
  "lessons": [
    {
      "scope": "global | case | component",
      "attribution": "true_fix | true_regression | stochastic | uncertain | insufficient | generalization",
      "statement": "Specific, causal, actionable lesson citing changed files/mechanisms and what to keep or avoid.",
      "evidence_case_ids": ["train-case-1"]
    }
  ]
}
```
"""
)


def build_evolve_user_prompt(
    *,
    iteration: int,
    patch_phase: str,
    accepted_candidate_ids: Sequence[str],
    component_source_options: Mapping[str, Sequence[str]],
    train_case_ids: Sequence[str],
    history_summary: str,
    enable_composition: bool,
) -> str:
    """Format user prompt for the Evolution Session."""
    comp_section = (
        json.dumps(component_source_options, ensure_ascii=False, indent=2)
        if enable_composition and component_source_options
        else "{}"
    )
    comp_note = (
        "Whole-file multi-parent composition is ENABLED using only keys/sources listed in "
        "`component_source_options`."
        if enable_composition
        else "Composition is DISABLED; return `component_sources: {}` and a single parent in `parent_ids`."
    )
    return (
        f"## Evolution Context\n"
        f"- Iteration: {iteration}\n"
        f"- Upcoming Patch Phase: {patch_phase}\n"
        f"- Selectable Accepted Candidates: {json.dumps(list(accepted_candidate_ids))}\n"
        f"- Upcoming Training Mini-Batch Case IDs: {json.dumps(list(train_case_ids))}\n"
        f"- Composition Policy: {comp_note}\n\n"
        f"## Selectable Component Source Options (whole-file composition)\n"
        f"```json\n{comp_section}\n```\n\n"
        f"## EvoDAG History\n{history_summary}\n\n"
        "Return ONLY the JSON object `{parent_ids, component_sources, rationale}`."
    )


def build_diagnose_patch_user_prompt(
    *,
    iteration: int,
    patch_phase: str,
    parent_cid: str,
    selection_parent_ids: Sequence[str],
    component_sources: Mapping[str, str],
    train_case_ids: Sequence[str],
    train_before_evidence: str,
    visible_files: str,
    editable_paths: Sequence[str],
    history_summary: str,
    enforce_steering_scope: bool,
    steering_forbidden_extensions: Sequence[str],
) -> str:
    """Format user prompt for the Diagnosis-Patch Session."""
    phase_guidance = CAPABILITY_PHASE_GUIDANCE if patch_phase == "capability" else STEERING_PHASE_GUIDANCE
    steering_rule = ""
    if patch_phase == "steering" and enforce_steering_scope:
        steering_rule = (
            f"\n**HARD VERIFIER BOUNDARY**: During steering phase, edits to files ending in "
            f"{list(steering_forbidden_extensions)} will be REJECTED.\n"
        )
    return (
        f"## Diagnosis-Patch Context\n"
        f"- Iteration: {iteration}\n"
        f"- Working Parent Candidate: {parent_cid} (selection parents: {list(selection_parent_ids)}, "
        f"composed sources: {dict(component_sources)})\n"
        f"- Current Training Mini-Batch ({len(train_case_ids)} cases): {json.dumps(list(train_case_ids))}\n"
        f"- Editable Scope Paths: {json.dumps(list(editable_paths))}\n"
        f"{steering_rule}\n"
        f"{phase_guidance}\n"
        f"## EvoDAG History & Accumulated Lessons\n{history_summary}\n\n"
        f"## Current Training Mini-Batch Outcomes & Traces (Before Patch)\n{train_before_evidence}\n\n"
        f"## Current Harness Files\n{visible_files}\n\n"
        "Return ONLY the JSON object `{intent, diagnosis, expected_effect, patch_category, "
        "patch_subtype, target_case_ids, edit_plan}`."
    )


def build_reflect_user_prompt(
    *,
    iteration: int,
    patch_phase: str,
    parent_cid: str,
    child_cid: str,
    train_case_ids: Sequence[str],
    before_score: float,
    after_score: float,
    accepted: bool,
    acceptance_reason: str,
    case_outcomes: Mapping[str, str],
    parent_dev_score: float | None,
    child_dev_score: float | None,
    diagnosis: str,
    intent: str,
    changed_units: Sequence[str],
    diff_text: str,
    before_after_evidence: str,
    history_summary: str,
) -> str:
    """Format user prompt for the Reflection Session (aggregate dev score only, zero dev traces)."""
    dev_section = "Development evaluation was not triggered (mini-batch patch was declined)."
    if child_dev_score is not None:
        p_str = f"{parent_dev_score:.4f}" if parent_dev_score is not None else "N/A"
        delta = f"{child_dev_score - parent_dev_score:+.4f}" if parent_dev_score is not None else "N/A"
        dev_section = (
            f"Aggregate Development Score: parent={p_str} -> child={child_dev_score:.4f} (delta={delta}). "
            "Remember: only this aggregate scalar is available; never speculate about unseen dev cases."
        )
    return (
        f"## Reflection Context\n"
        f"- Iteration: {iteration} | Patch Phase: {patch_phase}\n"
        f"- Parent: {parent_cid} -> Child: {child_cid}\n"
        f"- Training Mini-Batch Cases: {json.dumps(list(train_case_ids))}\n"
        f"- Mini-Batch Score: {before_score:.4f} -> {after_score:.4f} "
        f"(accepted={accepted}; reason={acceptance_reason})\n"
        f"- Per-Case Outcomes: {json.dumps(dict(case_outcomes), ensure_ascii=False)}\n"
        f"- Generalization Signal: {dev_section}\n\n"
        f"## Session 1 Diagnosis & Patch Intent\n"
        f"- Intent: {intent}\n"
        f"- Diagnosis: {diagnosis}\n"
        f"- Changed Units: {json.dumps(list(changed_units))}\n\n"
        f"## Applied Patch Diff\n```diff\n{diff_text or '(no textual diff)'}\n```\n\n"
        f"## Before vs After Training Traces\n{before_after_evidence}\n\n"
        f"## Prior EvoDAG History\n{history_summary}\n\n"
        "Return ONLY the JSON object `{lessons: [{scope, attribution, statement, evidence_case_ids}]}`."
    )
