# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Clean-room prompt templates faithfully implementing ModularRSI protocols."""

from __future__ import annotations

MODULE_LENSES: dict[str, dict[str, str]] = {
    "agent_loop": {
        "scope": "Iterative think-act-observe execution control, planning, error recovery, and retry logic.",
        "boundary": (
            "Owns execution flow and recovery; does NOT own completion judging (verification), "
            "raw observation formatting (observation), prompt compression (context_mgmt), or tool dispatch (tools)."
        ),
        "yardstick": (
            "Effective loops maintain a concise plan for multi-step work, inspect errors before retrying "
            "instead of repeating failed commands, and preserve task requirements across turns."
        ),
        "probes": (
            "Did the agent lose track of explicit task requirements, repeat identical failing actions, "
            "or fail to verify work before stopping?"
        ),
    },
    "observation": {
        "scope": "Processing and presenting environment feedback, preserving critical signals while trimming noise.",
        "boundary": (
            "Owns observation filtering/formatting; does NOT own loop decisions (agent_loop), "
            "tool execution (tools), or completion detection (verification)."
        ),
        "yardstick": (
            "Effective observation handling keeps error messages, exit codes, file paths, and key outputs "
            "visible while compacting repetitive noise."
        ),
        "probes": (
            "Were error messages, exit codes, or key paths truncated or buried in verbose output, "
            "causing the agent to act on incomplete feedback?"
        ),
    },
    "tools": {
        "scope": "Tool selection, invocation parsing, structured action helpers, and execution error handling.",
        "boundary": (
            "Owns tool parsing and execution helpers; does NOT own high-level loop planning (agent_loop), "
            "observation compression (observation), or completion detection (verification)."
        ),
        "yardstick": (
            "Effective tool layers parse model outputs robustly, handle multi-line edits reliably, "
            "and return clear diagnostics on malformed calls."
        ),
        "probes": (
            "Did tool parsing failures, awkward shell escaping, or missing helper actions waste turns "
            "or corrupt edits?"
        ),
    },
    "tool_use": {
        "scope": "Tool selection, invocation parsing, structured action helpers, and execution error handling.",
        "boundary": (
            "Owns tool parsing and execution helpers; does NOT own high-level loop planning (agent_loop), "
            "observation compression (observation), or completion detection (verification)."
        ),
        "yardstick": (
            "Effective tool layers parse model outputs robustly, handle multi-line edits reliably, "
            "and return clear diagnostics on malformed calls."
        ),
        "probes": (
            "Did tool parsing failures, awkward shell escaping, or missing helper actions waste turns "
            "or corrupt edits?"
        ),
    },
    "context_mgmt": {
        "scope": "Conversation history retention, summarization, and compression across long-horizon steps.",
        "boundary": (
            "Owns history retention and compression; does NOT own raw environment capture (observation), "
            "loop control (agent_loop), or completion judging (verification)."
        ),
        "yardstick": (
            "Effective context management preserves task specifications, discovered facts, and recent errors "
            "while compacting stale turns cleanly."
        ),
        "probes": (
            "Did context truncation or lossy summarization discard an earlier requirement, path, or error "
            "that forced redundant work or wrong output?"
        ),
    },
    "verification": {
        "scope": "Task completion detection and pre-termination evidence verification.",
        "boundary": (
            "Owns termination and completion checks; does NOT own the main control loop (agent_loop), "
            "observation capture (observation), or tool execution (tools)."
        ),
        "yardstick": (
            "Effective completion detection requires concrete verification evidence (checks, tests, "
            "output inspection) before accepting termination, without causing unnecessary extra turns."
        ),
        "probes": (
            "Did the agent terminate prematurely with unverified output, or keep spinning after the task "
            "was already solved?"
        ),
    },
}


def module_lens(module_name: str) -> dict[str, str]:
    """Return scope, boundary, yardstick, and starter probes for a module name."""
    preset = MODULE_LENSES.get(module_name)
    if preset is not None:
        return preset
    return {
        "scope": f"Functional harness module `{module_name}` within its declared editable files.",
        "boundary": f"`{module_name}` owns only its assigned files and responsibilities; defer other modules' work.",
        "yardstick": (
            f"Effective `{module_name}` behavior is general across tasks, addresses recurring execution "
            "weaknesses, and avoids overfitting to any single task."
        ),
        "probes": (
            f"Did a concrete weakness inside `{module_name}` cause divergence between passing and failing "
            "runs or measurable wasted effort?"
        ),
    }


CONTRAST_SYSTEM_PROMPT = (
    "You are a read-only contrastive diagnostician for ModularRSI. "
    "Evaluate whether a concrete, generalizable modification strictly inside the locked module "
    "would plausibly move the failing execution toward success. "
    "Never blame a module merely for being involved; if no concrete in-module change would help, "
    "report is_culprit=false. Respond with a single <contrast_finding> JSON block."
)

CONTRAST_USER_TEMPLATE = """Decide ONE counterfactual question: would changing module `{module}` actually \
improve this task's outcome?

## Locked Module: `{module}`
- Scope: {scope}
- Boundary: {boundary}
- Reference Yardstick: {yardstick}
- Diagnostic Probes: {probes}

## Editable Files in `{module}`
{module_files}

## Task: `{task_id}` (bucket={bucket}, contrast_source={contrast_source})
### Passing Roll{pass_origin}
{pass_block}

### Failing Roll
{fail_block}

## Decision Steps
1. Identify the concrete divergence point between passing and failing runs (or root failure mode if single-sided).
2. Run the counterfactual test for `{module}`:
   - YES and fits strictly within `{module}` files: set `is_culprit=true`, `fixable_now=true`,
     and describe a general mechanism.
   - YES but requires changes outside `{module}` architecture: set `is_culprit=true`, `fixable_now=false`.
   - NO (model variance, unrelated module, or not fixable in `{module}`): set `is_culprit=false`
     and optionally name `other_module`.

Return ONLY one block (replace every `<...>` placeholder with your actual value):
<contrast_finding>
{{
  "task": "{task_id}",
  "is_culprit": <true | false>,
  "locked_module": "{module}",
  "divergence": "<concise divergence evidence>",
  "would_change_outcome": "<counterfactual explanation>",
  "fixable_now": <true | false>,
  "suggested_change": "<general mechanism change inside {module}, or empty if not culprit>",
  "other_module": "<owning module if is_culprit is false and another module owns it, else empty>"
}}
</contrast_finding>"""


EFFICIENCY_SYSTEM_PROMPT = (
    "You are a read-only efficiency diagnostician for ModularRSI. "
    "Analyze a passing but wasteful trajectory and decide whether a safe, general improvement "
    "inside the locked module can reduce redundant steps without risking correctness. "
    "Respond with a single <contrast_finding> JSON block."
)

EFFICIENCY_USER_TEMPLATE = """This task PASSED but showed excessive steps or repeated actions.
Determine whether a concrete, correctness-preserving change in `{module}` can safely eliminate the waste.

## Locked Module: `{module}`
- Scope: {scope}
- Boundary: {boundary}

## Editable Files in `{module}`
{module_files}

## Task: `{task_id}` (all_pass_wasteful)
{roll_block}

## Rules
- Correctness comes first: if trimming waste risks breaking harder tasks, set `is_culprit=false`.
- Propose only generalizable efficiency improvements inside `{module}`.

Return ONLY one block (replace every `<...>` placeholder with your actual value):
<contrast_finding>
{{
  "task": "{task_id}",
  "is_culprit": <true | false>,
  "locked_module": "{module}",
  "divergence": "<where redundant effort occurred>",
  "would_change_outcome": "<how this makes execution leaner without hurting correctness>",
  "fixable_now": <true | false>,
  "suggested_change": "<general efficiency improvement inside {module}>",
  "other_module": ""
}}
</contrast_finding>"""


ROUTING_SYSTEM_PROMPT = (
    "You are a finding router for ModularRSI. Classify ONE diagnostic finding onto a search lane "
    "(incumbent, novelty, or out_of_scope) and an implementation action (modify, replace, add, or empty) "
    "grounded against the active files of the locked module. Return a single <routing> JSON block."
)

ROUTING_USER_TEMPLATE = """Route this finding against the active files in module `{module}`.

## Finding
{finding_json}

## Active Editable Files in `{module}`
{active_files_list}

## Scope Boundary
{boundary}

## Lane & Action Rules
- **Responsibility vs Quality Rule**: Route by **responsibility**, NOT by current quality.
  If an existing active file already owns this responsibility—even poorly or incompletely—you MUST
  choose `lane="incumbent"` (`modify` or `replace`), NOT `novelty`.
- `lane="incumbent"`: an existing active file already owns this responsibility (even if imperfectly).
  - `action="modify"`: tighten or fix the existing file in place.
  - `action="replace"`: replace the existing file's approach cleanly.
  - Must set `target_variant` to one of the active file paths listed above.
- `lane="novelty"`: NO existing active file covers this responsibility at all.
  - `action="add"`: add a new capability or section/module file.
  - Must provide a non-empty entry in `dismissals` for EVERY active file listed above
    explaining why it does not own this responsibility.
- `lane="out_of_scope"`: responsibility belongs to a different module.
  - `action=""` and set `other_module` to the owning module name.

Return ONLY one block:
<routing>
{{
  "lane": "incumbent | novelty | out_of_scope",
  "action": "modify | replace | add | ",
  "target_variant": "<active file path for incumbent, else empty>",
  "dismissals": {{"<active file>": "<why it does not cover this - novelty only>"}},
  "behavioral_delta": "<what the agent will do differently>",
  "causal_hypothesis": "<why this resolves the failure mode>",
  "rationale": "<concise grounding citing the file or trajectory evidence>",
  "other_module": "<owning module for out_of_scope, else empty>"
}}
</routing>"""


CLUSTER_SAME_SYSTEM_PROMPT = (
    "You judge whether two proposed harness modifications describe the SAME behavioral intervention "
    "such that implementing one would make the other redundant. Return JSON with keys `same` (bool) and `reason`."
)

CLUSTER_SAME_USER_TEMPLATE = """Compare two proposed interventions for module `{module}`.
Touching the same file is NOT enough; they are the same ONLY if they address the same underlying behavioral mechanism.

## Candidate Finding
- Behavioral delta: {delta}
- Causal hypothesis: {hypothesis}

## Existing Open Proposal (`{proposal_id}`)
- Behavioral delta: {p_delta}
- Causal hypothesis: {p_hypothesis}

Return ONLY valid JSON (replace `<true | false>` with boolean `true` or `false`):
{{"same": <true | false>, "reason": "<one concise sentence>"}}"""


DIFF_REVIEW_SYSTEM_PROMPT = (
    "You are a reward-blind code reviewer for ModularRSI. "
    "You see ONLY the diff, stated intent, and reward-redacted trajectory behavior. "
    "Judge (1) causal effectiveness against observed trajectory issues and (2) absence of task-specific overfitting. "
    "Return ONLY valid JSON matching the review verdict schema."
)

DIFF_REVIEW_USER_TEMPLATE = """Review this proposed modification to module `{module}` BEFORE execution validation.
You are strictly reward-blind: judge mechanism soundness and generalization, not scores.

## Stated Intent
{intent}

## Unified Diff (Parent -> Candidate)
```diff
{diff_text}
```

## Reward-Blind Trajectory Context
{trajectory_summaries}

## Review Criteria
1. **Effective**: Is there a concrete causal link between the modified mechanism and failure/waste
   patterns visible above?
2. **Non-Overfitting**: Reject hardcoded task names, task-specific filenames/answers, or narrow
   constants tuned to one task.
3. **Action Fit (MODIFY/REPLACE vs ADD)**:
   - For `modify` / `replace`: verify the edit improves the targeted mechanism without silently
     dropping existing safeguards.
   - For `add`: verify the new file/capability fills a genuine missing responsibility rather than
     duplicating an existing file.
4. If rejecting, classify `reject_class`:
   - `"proposal"`: the direction itself is unjustified or inherently task-specific/overfit.
   - `"implementation"`: the direction is sound, but this code/text edit has a fixable flaw; provide `repair_brief`.

Return ONLY valid JSON (replace every `<...>` placeholder with your actual verdict):
{{
  "decision": "<accept | reject>",
  "reject_class": "<none | proposal | implementation>",
  "reason": "<one concise sentence>",
  "repair_brief": "<fix instructions if reject_class is implementation, else empty>"
}}"""


ACTION_GUIDANCE: dict[str, str] = {
    "modify": (
        "- Action Mode (`modify`): Refine and tighten the targeted file in place while preserving its existing "
        "interfaces and validated behaviors."
    ),
    "replace": (
        "- Action Mode (`replace`): Replace the targeted file's flawed strategy cleanly while keeping compatible "
        "entry points and module contracts."
    ),
    "add": (
        "- Action Mode (`add`): Introduce a genuinely new helper file or capability inside this module without "
        "duplicating or breaking existing active files."
    ),
}


MODIFY_PROPOSAL_TEMPLATE = """Implement ONE selected ModularRSI proposal strictly inside module `{module}`.

## Proposal `{proposal_id}` (lane={lane}, action={action})
- Target file: {target_file}
- Behavioral delta: {behavioral_delta}
- Causal hypothesis: {causal_hypothesis}
{action_guidance}

## Complete Supporting Evidence ({n_findings} finding(s))
{findings_block}

## Module Evolution History (preserve prior valid gains; avoid taboo changes)
{evolution_history}
{repair_section}
## Implementation Rules
1. Make the change general across ALL supporting findings, never specialized to a single task name or literal answer.
2. Modify ONLY editable files belonging to `{module}` (ScopeGuard enforces module isolation).
3. Keep changes clean, minimal, and syntactically valid."""


MODIFY_REPAIR_SECTION = """
## Second Implementer Brief (prior build rejected for implementation flaw)
The reviewer confirmed the direction is sound but rejected the previous implementation:
{repair_brief}
Rebuild cleanly from the parent snapshot without repeating that flaw.
"""


GATE_REPAIR_TEMPLATE = """Repair a candidate modification to module `{module}` that failed a gate ({gate_name}).
Keep the original behavioral intent; fix ONLY the concrete defect reported below.

## Original Intent
{intent}

## Gate Failure Details
{failure_details}

## Current Candidate Diff vs Parent
```diff
{diff_text}
```

Fix the root defect cleanly within `{module}`'s editable files without removing the intended general mechanism."""


INTEGRATION_ANALYZE_SYSTEM_PROMPT = (
    "You are a cross-module integration diagnostician for ModularRSI. "
    "Inspect trajectories from the newly combined multi-module harness and detect redundant mechanisms, "
    "conflicting instructions/behaviors, or coordination mismatches across modules. "
    "Do NOT invent brand-new features. Return ONLY valid JSON."
)

INTEGRATION_ANALYZE_USER_TEMPLATE = """Analyze the combined multi-module harness after independent module evolution.

## Independently Evolved Modules & Diffs vs Baseline
{module_diffs}

## Combined Harness Train Trajectories
{trajectories}

## Task
Identify whether there is a concrete cross-module conflict, duplicated mechanism, or coordination flaw.
Prefer in order: (1) retire redundancy, (2) merge overlapping evolved behaviors, (3) minimal coordination repair.
Do NOT propose brand-new capabilities or benchmark-specific hacks.

Return ONLY valid JSON (replace every `<...>` placeholder with your actual values):
{{
  "has_conflict": <true | false>,
  "addressed": "<short label of conflict/redundancy>",
  "interaction": "<which modules interact and how>",
  "new_capability": "<yes | no>",
  "repair_plan": "<concrete minimal cross-module coordination fix, or empty if no conflict>"
}}"""


INTEGRATION_REPAIR_TEMPLATE = """Perform ONE coherent cross-module integration repair on the combined harness.
This is integration run-in, NOT feature expansion: do NOT add new capabilities or task-specific rules.

## Conflict Summary
- Addressed: {addressed}
- Module Interaction: {interaction}
- Repair Plan: {repair_plan}

## Independently Evolved Module Diffs
{module_diffs}

Apply the minimal, coherent cross-module cleanup across editable files while preserving validated gains."""


FUNCTION_MERGE_ANALYZE_SYSTEM_PROMPT = (
    "You are a redundancy auditor for ModularRSI's Function Merge stage. "
    "Inspect the evolved files of one module and identify overlapping or duplicate rules/functions "
    "that can be consolidated without losing any learned capability. Return ONLY valid JSON."
)

FUNCTION_MERGE_ANALYZE_USER_TEMPLATE = """Audit evolved module `{module}` for redundant or overlapping \
functions, helpers, or prompt rules introduced across evolution steps.

## Current Module Files
{module_files}

## Module Diff vs Initial Baseline
```diff
{diff_text}
```

Return ONLY valid JSON (replace `<true | false>` with boolean `true` or `false`):
{{
  "needs_merge": <true | false>,
  "merge_plan": "<concise plan to consolidate overlapping functions/rules while preserving all capabilities>"
}}"""


FUNCTION_MERGE_EDIT_TEMPLATE = """Consolidate redundant or overlapping logic inside module `{module}` \
(ModularRSI Function Merge stage).

## Merge Plan
{merge_plan}

## Rules
1. Merge duplicate or overlapping functions/rules cleanly inside `{module}`'s editable files.
2. Preserve EVERY validated capability and safeguard already present.
3. Do NOT introduce new unrequested behavior or task-specific logic."""
