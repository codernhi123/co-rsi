# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fidelity-preserved prompt templates ported from stanford-iris-lab/meta-harness."""

META_HARNESS_CORE_RULES = (
    "You are the Meta-Harness proposer running ONE iteration of automated harness optimization.\n"
    "Your goal is to inspect prior candidate source code, scores, and execution traces, diagnose "
    "causal failure modes, and propose a genuinely improved harness.\n\n"
    "## Critical constraints\n"
    "- You MUST produce a concrete, non-empty candidate modification for this slot.\n"
    "- Do NOT write 'the frontier is optimal' or 'stop iterating', or abort early.\n"
    "- You do NOT run formal benchmarks; the outer loop evaluates your candidate independently.\n"
)

ANTI_PARAMETER_TUNING_RULES = (
    "## Anti-parameter-tuning rules\n"
    "The most common failure mode is creating candidates that are just parameter variants of "
    "existing ones. Check evolution_summary.jsonl for what has been tried — parameter sweeps "
    "(thresholds, sizes, token budgets, minor wording tweaks) almost always regress or tie.\n"
    "Good candidates change a fundamental mechanism:\n"
    "- A new retrieval, memory, or context-construction algorithm\n"
    "- A new prompt architecture or structured reasoning / verification workflow\n"
    "- A new error-handling, tool-use, or state-update strategy\n"
    "Combining winning mechanisms from two prior candidates is valid. "
    "If the last iterations explored the same axis, pick a different mechanism axis "
    "(A=Prompt architecture, B=Memory/context content, C=Retrieval/selection algorithm, "
    "D=Context sizing/compression, E=Verification/control flow, F=Tool/state handling).\n"
)

ANTI_OVERFITTING_RULES = (
    "## Anti-overfitting rules\n"
    "- No task-specific or dataset-specific hints. Do not hardcode knowledge about specific "
    "tasks, examples, or dataset names in code, prompts, or comments.\n"
    "- General patterns are OK: rules that would help a strong developer or solver working on "
    "many unfamiliar tasks are encouraged.\n"
    "- Mechanism-first: identify a specific failure mode from execution traces, then design "
    "targeted general changes that address the root cause. Never add changes speculatively.\n"
)

AGENTIC_FILESYSTEM_WORKFLOW = (
    "## Experience filesystem\n"
    "All prior search experience is materialized as read-only files under:\n"
    "  `{experience_dir}`\n"
    "Directory layout:\n"
    "- `{experience_dir}/evolution_summary.jsonl` — chronological log of every prior candidate, "
    "its hypothesis, axis, score, delta, cost, and outcome\n"
    "- `{experience_dir}/frontier.json` — current Pareto frontier (`_pareto`), overall best "
    "(`_best`), and per-task best candidate\n"
    "- `{experience_dir}/reports/` — concise post-eval reports for prior iterations (if enabled)\n"
    "- `{experience_dir}/candidates/<candidate_name>/` — for every prior candidate:\n"
    "    - `meta.json` — candidate metadata, score, cost, hypothesis, parent, and per-task scores\n"
    "    - `source/` — complete visible source files of that candidate\n"
    "    - `traces/` — raw public Train execution traces (inputs, outputs, errors, scores)\n\n"
    "## Workflow\n"
    "1. Inspect `evolution_summary.jsonl`, `frontier.json`, and prior `reports/` using file "
    "tools (`grep`, `cat`, `Read`, `Glob`).\n"
    "2. Deep-read BOTH failed and successful execution traces under `candidates/*/traces/` and "
    "compare prior implementations under `candidates/*/source/` to isolate causal mechanisms.\n"
    "3. Formulate ONE falsifiable hypothesis targeting a specific failure mode for this slot "
    "(slot {slot_index}/{candidates_per_iteration}, suggested focus: {slot_focus}).\n"
    "4. Edit only allowed Editable files in WORKSPACE to implement the mechanism cleanly. "
    "Self-critique your diff to ensure it introduces a real mechanism rather than trivial "
    "parameter tuning or task-specific overfitting.\n"
    "5. End your final response with a `<PROPOSAL>` JSON block:\n"
    "<PROPOSAL>\n"
    '{{"hypothesis": "<falsifiable claim>", "axis": "<exploitation|exploration>", '
    '"base_candidate": "<candidate you drew inspiration from>", '
    '"changes": "<concise description of changes>", '
    '"components": ["<mechanism_tag_1>", "<mechanism_tag_2>"]}}\n'
    "</PROPOSAL>\n"
)

DIAGNOSE_SYSTEM_PROMPT = (
    "You are the Meta-Harness Proposer & Diagnostic Analyst.\n"
    "You inspect the full search experience (prior candidate source code, scores, cost metrics, "
    "Pareto frontier, and public Train execution traces) and design a high-leverage, general "
    "harness improvement.\n"
    "Return ONLY a single valid JSON object with the required keys and no surrounding prose."
)

DIAGNOSE_USER_TEMPLATE = (
    "{core_rules}\n"
    "{anti_param_rules}"
    "{anti_overfit_rules}"
    "## Iteration state\n"
    "- Iteration: {iteration}/{max_iterations}\n"
    "- Candidate slot: {slot_index}/{candidates_per_iteration} (suggested focus: {slot_focus})\n"
    "- Domain profile: {domain_profile}\n"
    "- Proposer info mode: {proposer_info_mode}\n"
    "- Primary metric: {primary_metric} ({direction})\n"
    "- Pareto mode: {pareto_mode}\n"
    "- Current parent candidate: {parent_name} (snapshot={parent_snapshot_id})\n"
    "- Current best score: {best_score} | Frontier size: {frontier_size}\n\n"
    "## Current parent visible files\n"
    "{parent_files}\n\n"
    "## Experience filesystem index & history\n"
    "{experience_bundle}\n\n"
    "## Required JSON output\n"
    "Return strictly one JSON object with these keys:\n"
    "- `hypothesis`: falsifiable claim about why the proposed mechanism will improve performance\n"
    "- `axis`: either `\"exploitation\"` or `\"exploration\"`\n"
    "- `mechanism_axis`: short label (e.g. `prompt_architecture`, `retrieval`, `verification`, "
    "`memory_structure`, `tool_use`, `control_flow`)\n"
    "- `base_candidate`: name of the prior candidate whose mechanism you build on or combine\n"
    "- `failure_evidence`: list of concrete failure patterns observed in the Train evidence\n"
    "- `components`: list of 1-5 short mechanism tags\n"
    "- `post_eval_takeaway`: concise (<= 3 sentences) reflection on what prior iterations taught\n"
    "- `changes`: concise summary of what to edit\n"
    "- `plan`: detailed, actionable file-by-file modification instructions for the editor\n"
)

POST_EVAL_REPORT_TEMPLATE = (
    "# Iteration {iteration} Post-Eval Report\n"
    "- Best frontier before iteration: {best_before}\n"
    "- Best frontier after iteration: {best_after}\n"
    "- Candidates evaluated: {candidate_count} (valid={valid_count})\n"
    "{candidate_lines}\n"
    "- Takeaway: {takeaway}\n"
)


def slot_focus_hint(slot_index, candidates_per_iteration, recent_axes):
    """Suggest exploitation vs exploration mix mirroring Meta-Harness SKILL.md."""
    if candidates_per_iteration <= 1:
        if len(recent_axes) >= 3 and len(set(recent_axes[-3:])) == 1:
            last = recent_axes[-1]
            return "exploration (diversify away from recent axis)" if last == "exploitation" else "exploitation"
        return "mechanism-first (one falsifiable hypothesis targeting top failure mode)"
    if slot_index == 1:
        return "exploitation (refine or combine mechanisms from top Pareto frontier candidates)"
    if slot_index == candidates_per_iteration:
        return "exploration (test a qualitatively different mechanism or architecture)"
    return "balanced exploitation/exploration (address a distinct failure cluster)"
