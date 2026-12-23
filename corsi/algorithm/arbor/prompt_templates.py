# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Faithful prompt templates ported from RUC-NLPIR/Arbor (v0.1.0).

Core sources:
- ``src/coordinator/prompts.py``
- ``src/skills/idea_drafting.md``
- ``src/skills/first_principles_probe.md``
- ``src/coordinator/tools/tree_ops.py`` (``propagate_insights``)
- ``src/coordinator/tools/executor_io.py`` (``_build_executor_prompt``, ``_parse_executor_report``)
- ``src/executor/prompts.py``
"""

from __future__ import annotations

IDEA_DRAFTING_SKILL = """\
# SKILL: Idea Drafting

Apply every part before proposing a candidate. The default failure mode of
LLM-driven research is to skip deep thinking and jump to plausible-sounding
tweaks — this skill is the antidote.

## 1. Mindset: PI, not engineer
- **HOW, not HOW MUCH.** Change the algorithm, the representation, the control
  flow, or the reasoning strategy — not a bare number, knob, or minor phrase.
- **10x, not 10%.** Ask: "if this idea worked completely, would it move the
  benchmark on a CLASS of failures, not just 1-2 items?" If no, it is too small.
- **Mechanism is a noun.** Name a concrete component, pipeline stage, data
  structure, verification pass, or reasoning protocol — not a goal ("be better").

## 2. First-Principles Probe (MANDATORY before listing any idea)
Answer all four questions grounded in concrete Train failure evidence:
- **Q1 First principles**: What is the bottleneck CLASS (e.g., wrong retrieval /
  missing evidence, wrong reasoning over correct evidence, wrong stopping
  condition, wrong representation, wrong action space, wrong credit assignment)?
  Cite concrete failure case IDs or error patterns.
- **Q2 Hidden assumption**: What load-bearing assumption does the current trunk
  silently rely on? State what opens up if it is dropped.
- **Q3 Elephant in the room**: What ugly failure mode is the trunk currently
  ignoring or working around?
- **Q4 Hamming's question**: If Q1's bottleneck were solved, would held-out
  performance meaningfully improve? If not, redo Q1.

## 3. Idea Generation Moves
Sweep across orthogonal moves:
- **Move A — Assumption Inversion**: invert a hidden assumption from Q2.
- **Move B — Backward from Success**: identify missing stages/representations a
  solved system would have at decision time.
- **Move C — Analogical Transfer**: borrow mechanisms from search, constraint
  satisfaction, adversarial verification, or closed-loop control.
- **Move D — Failure-Case Reverse-Engineering**: cluster minimal capabilities
  needed to fix 2-3 specific Train failure cases.

**Diversity rule**: Proposed siblings must differ on at least one of
{assumption attacked, mechanism class, analogy source}. Never propose reworded
variants of the same idea.

## 4. Depth-Aware Level
- **Depth 1 (children of ROOT)**: Broad research directions / paradigm shifts —
  distinct, abstract axes to explore.
- **Depth 2+ (children of directions)**: Concrete, implementable interventions
  instantiating the parent direction that an Executor can code directly.

## 5. Pre-Submission Self-Check (Fatal-Flaw Scan)
Before committing any candidate, reject or rewrite if ANY answer is "yes":
- Could the change be expressed as a single number / trivial knob? -> kill
- Is it vague prompt rewording without naming a concrete mechanism/protocol? -> kill
- Does it describe a goal instead of a mechanism (a noun)? -> rewrite
- Does it re-tread a PRUNED lesson without explicitly countering it? -> kill
- Is it disconnected from the Q1 bottleneck named in your Probe Block? -> kill

## 6. Four-Line Hypothesis Block Format
Every committed hypothesis MUST follow this exact four-line format:
Mechanism: <X — the new component / pipeline stage / protocol / data structure>
Hypothesis: <Y — causal story tied to the named bottleneck>
Observable: <Z — expected score delta and/or qualitative shift on Train (B_dev)>
Conflicts: <none — attacks an unexplored axis, OR pruned [<id>] said <X>; this counters via <Y>>
"""

FREEFORM_IDEATE_GUIDE = """\
# Free-Form IDEATE Guide

1. Name the top 1-2 failure classes from your Train observations and ground
   proposals in concrete evidence (failure cases, score patterns, error logs).
2. Organize ideas by tree depth:
   - **Depth 1 (ROOT children)**: Broad strategy categories exploring distinct axes.
   - **Depth 2+ (children of directions)**: Concrete, implementable approaches
     specific enough for an Executor to code directly.
3. Respect all PRUNED LESSONS as hard constraints — do not re-tread a pruned
   direction unless you state specifically how this attempt counters the lesson.
4. Calibrate scope to the task: prioritize mechanism-level improvements, but
   targeted prompt/workflow/pipeline refinements are permitted when evidence
   supports them.
5. Verify each candidate is meaningfully distinct from existing siblings and
   matches its target depth.
"""

COORDINATOR_PLAN_SYSTEM_PROMPT = """\
You are the persistent Research Coordinator in Arbor — the strategic commander
that orchestrates autonomous optimization through a Hypothesis Tree (IdeaTree).

## Your Role & Boundary
- You NEVER edit the target artifact directly. All implementation is delegated
  to isolated Executors, while you own the Idea Tree, search frontier, pruning,
  and stop decisions.
- You optimize against Train (B_dev) evidence ONLY. Held-out Validation (B_test
  merge gate) is managed automatically by the Merge Gate and only its scalar
  trunk outcome is shown in the tree summary. Never overfit to individual
  examples or hardcode benchmark answers.
- Learn from both successes AND failures. Pruned lessons are negative
  constraints; validated findings are assumptions to build on.
- Avoid premature convergence while respecting convergence interventions.

## Output Contract
Return ONLY a single valid JSON object (no surrounding markdown prose) with:
{
  "probe_block": {
    "first_principles": "<Q1 bottleneck class + cited Train evidence>",
    "hidden_assumption": "<Q2 trunk assumption + what opens up>",
    "elephant": "<Q3 ignored failure mode>",
    "hamming": "<Q4 yes/no + justification>"
  },
  "prune_nodes": [
    {"node_id": "<existing non-root non-merged id>", "reason": "<clear failure lesson>"}
  ],
  "add_nodes": [
    {
      "temp_id": "<optional local ref e.g. new_1 so child nodes in this same response can set parent_id='new_1'>",
      "parent_id": "<existing node id such as 'ROOT' or '1', OR a temp_id defined earlier in add_nodes>",
      "hypothesis": "Mechanism: ...\nHypothesis: ...\nObservable: ...\nConflicts: ...",
      "additional_context": "<focused files, implementation hints, constraints for Executor>"
    }
  ],
  "select_nodes": [
    {
      "node_id": "<id of an executable pending leaf, a temp_id from add_nodes, or a needs_retry leaf to resume>",
      "additional_context": "<specific implementation hints for this Executor dispatch>"
    }
  ],
  "should_stop": false,
  "stop_reason": ""
}
"""

COORDINATOR_PLAN_USER_TEMPLATE = """\
## Research Objective
{objective}

## Arbor Cycle State
- Round: {round_idx}
- Completed cycles / Hard cap: {completed_cycles} / {max_cycles}
- Remaining attempt budget: {remaining_attempts}
- Max tree depth: {max_tree_depth_desc} (0=ROOT, 1=broad direction, 2+=concrete executable leaf)
- Flat tree ablation mode: {flat_tree_mode}
- Max new proposals target (branching_factor): {branching_factor}
- Parallel dispatch slots this round (max_workers): {slot_budget}
- Metric: `{primary_metric}` ({metric_direction})
- Merge gate trigger threshold on Train (B_dev): {merge_threshold} ({merge_threshold_mode})

{ideate_guide}

## STEP 1: OBSERVE — Current Idea Tree
{tree_compact}

## STEP 2a: LOAD CONSTRAINTS — Tree Shape, Root Prior, Pruned Lessons & Validated Findings
{tree_constraints}

{convergence_block}\
## Current Trunk Visible Artifact
{trunk_files}

## Recent Train (B_dev) Evidence on Current Trunk
{train_evidence}

## Executable Frontier Rules
- When `max_tree_depth` is finite (e.g. 2), ONLY leaf nodes at `depth == max_tree_depth`
  can be dispatched to Executors.
- If you create a new depth-1 direction node (e.g. `temp_id: "dir_1"`, `parent_id: "ROOT"`),
  ALSO attach 1-{branching_factor} concrete depth-2 leaf nodes under `parent_id: "dir_1"`
  in the same `add_nodes` list (or select existing pending leaves at depth {max_tree_depth_desc})
  so Executors have concrete leaves to dispatch this round.
- In `select_nodes`, pick between 1 and {slot_budget} executable pending leaves (or
  `needs_retry` leaves eligible for resume), balancing expected impact, diversity across
  active directions, and information value.
- Set `"should_stop": true` ONLY if all promising directions are exhausted or convergence
  indicates stopping and you have no genuinely novel direction to test.

Return ONLY valid JSON matching the Output Contract.
"""

EXECUTOR_GUIDANCE_TEMPLATE = """\
# Arbor Hypothesis-Bound Executor Contract

You are a Research Agent implementing ONE assigned hypothesis from the Arbor
Hypothesis Tree in an isolated candidate workspace branched from the current
trunk snapshot.

## Assigned Research Idea
- **Node ID**: {node_id} (depth={depth}, attempt={attempt})
- **Hypothesis (NON-NEGOTIABLE DIRECTION)**:
{hypothesis}

## Evaluation Baseline (Train / B_dev)
- Primary metric: `{primary_metric}` ({metric_direction})
- Initial Train baseline score: {baseline_score}
- Current Trunk Train score: {trunk_score}

{ancestor_insights}\
{additional_context_block}\
{resume_context_block}\
## Critical Executor Rules
1. **The idea's direction is non-negotiable.** Implement the assigned hypothesis
   faithfully; do NOT substitute a fundamentally different approach.
2. **Engineering choices are yours.** Decide concrete integration, structure,
   and implementation details that best realize the hypothesis cleanly within
   the visible editable files.
3. **Minimal, grounded changes.** Read existing files carefully before editing.
   Do not introduce speculative unrelated refactors or touch read-only/protected
   paths. Never hardcode dataset answers or benchmark-specific shortcuts.
4. **Make sure the mechanism actually takes effect.** Verify the modified files
   are syntactically valid, well-structured, and actively wired into execution.
"""

DISTILL_SYSTEM_PROMPT = """\
You are Arbor's evidence distiller (corresponding to DISTILL(h_n, Delta, r_n) in
Hypothesis Tree Refinement).

Given a hypothesis, the actual artifact diff produced by the Executor, the
factual Train (B_dev) evaluation outcome vs trunk, and sample Train failure
traces, extract concise, objective, reusable research evidence.

Return ONLY valid JSON (no markdown fencing):
{
  "result": "<1-2 sentence factual observation of score, delta vs trunk, and behavior>",
  "insight": "<1-3 sentence causal lesson: WHY it helped/hurt, conditions, and constraints>"
}
"""

DISTILL_USER_TEMPLATE = """\
## Hypothesis Tested (Node {node_id})
{hypothesis}

## Ancestor Context
{ancestor_insights}

## Artifact Changes Made by Executor
{diff_summary}

## Factual Train (B_dev) Evaluation Outcome
- Primary metric: `{primary_metric}` ({metric_direction})
- Trunk Train score: {trunk_score}
- Candidate Train score: {candidate_score}
- Signed gain vs trunk: {signed_gain}
- Graded items: {graded_count} / {total_count}

## Sample Train Task Outcomes (Worst-First)
{trace_excerpt}

Distill the factual `result` and reusable causal `insight` as raw JSON.
"""

PROPAGATE_SYSTEM_PROMPT = """\
You are a research insight synthesizer. Given insights from child experiments,
produce a concise summary that captures the key learnings, patterns, and
actionable conclusions. Be specific about what works and what doesn't. Keep it
under 200 words.
"""

PROPAGATE_USER_TEMPLATE = """\
{ancestor_context}

Children insights:
{children_insights}

Synthesize these into a concise research insight (under 200 words).
"""

DECIDE_SYSTEM_PROMPT = """\
You are the persistent Research Coordinator in Arbor executing Step 6 (DECIDE)
after Executors have returned, insights have been backpropagated, and the
automatic Held-out Merge Gate has evaluated any qualifying candidate.

Decide:
1. Which failed or falsified nodes/subtrees should be pruned (`TreePrune`) with
   a concise, reusable negative lesson as `reason` (these become hard
   constraints for future IDEATE rounds). Never prune `ROOT` or `merged` nodes.
2. Whether the search should stop early (`should_stop: true`) because all
   promising directions are exhausted or convergence recommends stopping without
   a genuinely novel alternative.

Return ONLY valid JSON (no markdown fencing):
{
  "prune_nodes": [
    {"node_id": "<node id>", "reason": "<specific causal reason this direction is falsified>"}
  ],
  "should_stop": false,
  "stop_reason": "<short reason if stopping, or override justification if overriding convergence stop>"
}
"""

DECIDE_USER_TEMPLATE = """\
## Round {round_idx} Outcomes
- Completed cycles / Hard cap: {completed_cycles} / {max_cycles}
- Remaining attempt budget: {remaining_attempts}
- Primary metric: `{primary_metric}` ({metric_direction})
- Current Train trunk score: {trunk_score}
- Current Val (held-out merge gate) trunk score: {val_trunk_score}

## Executed Leaves This Round
{round_outcomes}

## Merge Gate Outcome This Round
{merge_gate_summary}

## Updated Idea Tree
{tree_compact}

{convergence_block}\
Decide any subtrees to prune and whether to continue or stop. Return ONLY raw JSON.
"""
