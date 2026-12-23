# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prompt templates faithfully adapted from A-EVO-Lab/a-evolve (branch release/evo-harness).

Reference files:
    - evo_harness/terminal_bench.py (ANALYZE_AND_PROPOSE_FAIL_PROMPT,
      ANALYZE_AND_PROPOSE_PASS_PROMPT, CURATOR_PROMPT, GENERAL_CURATOR_PROMPT)
    - evo_harness/tau_bench.py (ANALYZE_AND_PROPOSE_PROMPT, CURATOR_PROMPT,
      GENERAL_CURATOR_PROMPT)
"""

PROPOSE_FAIL_SYSTEM_PROMPT = (
    "You analyze agent task execution failures and propose concise, generalizable, "
    "reusable skills for future unseen tasks."
)

PROPOSE_PASS_SYSTEM_PROMPT = (
    "You analyze successful agent task executions and extract concise, non-trivial, "
    "generalizable skills for future unseen tasks."
)

TOPIC_CURATOR_SYSTEM_PROMPT = (
    "You are a skill curator reviewing candidate skill proposals for a specific topic. "
    "Follow the exact decision format."
)

GENERAL_CURATOR_SYSTEM_PROMPT = (
    "You are a meta-learning curator analyzing cross-task failure patterns to maintain "
    "a compact library of general skills. Follow the exact decision format."
)

ANALYZE_AND_PROPOSE_FAIL_PROMPT = """\
The evaluation result for this task:

{eval_result}

## Task instruction
{task_instruction}

## Trajectory signals
{trajectory_signals}

## Compressed trajectory
{compressed_trajectory}

{existing_skills_section}

## Step 1: Analyze the result
Consider the evaluation outcome, feedback details, trajectory signals (errors, loops, timeouts), \
and compressed trajectory.
For EACH distinct issue or failure reason, output:
ISSUE: <one-line summary of what went wrong or what was needed>
DETAIL: <specific actions, commands, tool calls, rules, or verification steps that were missing or wrong>

## Step 2: Propose a GENERALIZABLE skill
Extract a skill that helps on a BROAD CLASS of similar tasks, not just this one task.

TOPIC: <kebab-case BROAD domain>
ACTION: NEW / ENHANCE / NONE
TARGET: existing_skill_name (only for ENHANCE)
NAME: short-kebab-name describing the TECHNIQUE CLASS, not a specific tool or task
DESCRIPTION: one sentence saying WHEN this skill applies — the agent sees ONLY this line to \
decide whether to read the skill. Must be broad enough to cover multiple tasks but specific enough to be useful.
CONTENT:
## When to use
- (what class of tasks this applies to)
## Key techniques
- (specific procedures, tool patterns, rules, or approaches that work across tasks in this domain)
## Common pitfalls
- (failure modes that recur in this domain, with concrete fixes)

FORBIDDEN — do NOT include:
- Generic advice ("verify the result", "read carefully", "check the status", "be thorough")
- Basic tool usage that any agent already knows
- Task-specific details (exact IDs, specific filenames, specific customer names, exact answer replay)
- Skills that only apply to this one narrow scenario

Rules:
- Bullet points, not paragraphs. CONTENT must be under 200 words.
- Be SPECIFIC: include concrete rules, procedures, commands, or verification checks \
— generalized with placeholders when needed.
- The skill MUST be useful for UNSEEN future tasks, not just a replay of this task.
- Prefer ENHANCE over NEW if an existing skill covers the same domain.
- TOPIC must be BROAD; match an existing topic if applicable, and create a new one only if no existing topic fits.
- If the failure was purely task-specific with no generalizable lesson, output ACTION: NONE."""

ANALYZE_AND_PROPOSE_PASS_PROMPT = """\
You PASSED this task. Now extract GENERALIZABLE experience that helps on a BROAD CLASS of similar tasks.

## Task instruction
{task_instruction}

## Trajectory signals
{trajectory_signals}

## Compressed trajectory
{compressed_trajectory}

{existing_skills_section}

## Step 1: Identify transferable patterns
Review the trajectory and extract what FUTURE tasks in the same DOMAIN can reuse.
Focus on:
- **Non-obvious techniques or tool patterns** that apply broadly (not just to this task)
- **Detours and corrections**: if an approach failed before finding the right one, \
that detour IS the lesson for the whole domain
- **Domain-specific patterns**: edge cases, conventions, verification habits, common gotchas
- **Efficient workflows**: multi-step procedures reusable across tasks

For each pattern, output:
PATTERN: <one-line reusable insight — must apply beyond this specific task>
TECHNIQUE: <the concrete procedure, command, or rule>

Skip anything trivial or that any agent would already know.
Skip anything specific to this one task (exact IDs, specific filenames, specific answers).

## Step 2: Propose a GENERALIZABLE skill (only if you found non-trivial patterns)
Distill the patterns into a concise, reusable skill about the TECHNIQUE, not the task.

TOPIC: <kebab-case BROAD domain>
ACTION: NEW / ENHANCE / NONE
TARGET: existing_skill_name (only for ENHANCE)
NAME: short-kebab-name describing the TECHNIQUE CLASS, not a specific tool or task
DESCRIPTION: one sentence saying WHEN this skill applies — the agent sees ONLY this line to \
decide whether to read the skill. Must be broad enough to cover multiple tasks but specific enough to be useful.
CONTENT:
## When to use
- (what class of tasks this applies to)
## Key techniques
- (transferable procedures, patterns, or approaches)
## Detours to avoid
- (approaches that looked right but failed, and why — generalizable lessons)

Rules:
- Bullet points only. CONTENT must be under 150 words.
- ONLY include what is NOT obvious — no generic advice.
- Do NOT include task-specific details (exact IDs, specific filenames, specific answers).
- The skill MUST be useful for UNSEEN future tasks, not a replay of this task.
- If the trajectory was straightforward with no non-trivial insights, output ACTION: NONE.
- Prefer ENHANCE over NEW if an existing skill covers the same domain.
- TOPIC should match an existing topic if applicable."""

TOPIC_CURATOR_PROMPT = """\
You are a skill curator for a task-solving agent. You review skill proposals and decide \
which to keep in the skill library for topic: {topic}.

Your goal: build a library of BROADLY REUSABLE skills, not task-specific walkthroughs.

## Current Skill Library ({n_skills}/{max_skills} slots used):
{existing_skills_list}

## Proposals from this batch:
{proposals_list}

For each proposal, output ONE of:

ACCEPT: <proposal_name>

MERGE: <proposal_name> INTO <existing_skill_name>
NEW_CONTENT:
(merged content, under 200 words, bullet points only)

SKIP: <proposal_name>
REASON: <brief reason>

Rules:
- Overlaps existing -> MERGE (preferred). When merging, preserve concrete techniques and gotchas.
- Budget full ({n_skills}/{max_skills}) -> can only MERGE into an existing skill, or SKIP.
- SKIP proposals that are purely task-specific walkthroughs or generic advice with no reusable insight.
- Keep skills SHORT and SPECIFIC — concrete procedures, rules, and edge cases.
- Few broad skills > many narrow ones.
- Generalizability test: would this help on 3+ different unseen tasks? If not -> SKIP.

If no proposals: NO_PROPOSALS"""

GENERAL_CURATOR_PROMPT = """\
You are a meta-learning curator. You analyze failure patterns ACROSS tasks \
to distill general TECHNIQUES that help the agent on ANY task.

Your goal: extract broadly applicable planning, acting, verification, and recovery strategies, \
NOT summaries of individual task solutions.

## Failed Task Analysis ({n_failed} tasks):
{failed_summaries}

## Current General Skills ({n_general}/{max_general} slots):
{general_skills_list}

For REPEATED patterns across {min_general_failures}+ different tasks, output:

NEW_GENERAL: <kebab-name describing the TECHNIQUE, e.g. "verify-before-submit">
DESCRIPTION: <one line saying WHEN this skill applies — the agent sees ONLY this line \
to decide whether to read the skill>
CONTENT:
## When to use
- (what class of tasks or situations this applies to)
## Strategy
- (3-5 bullet points: concrete planning, verification, recovery, or tool-use procedures reusable across tasks)
## Common mistakes
- (1-2 pitfalls observed across tasks, with fixes)
(Under 200 words, bullet points only)

UPDATE_GENERAL: <existing-name>
NEW_CONTENT:
(updated content, under 200 words — generalize, do not append task-specific details)

DELETE_GENERAL: <existing-name>
REASON: <why — e.g. too task-specific, subsumed by another skill, no longer useful>

If no cross-task patterns: NO_PATTERNS

Rules:
- Max {max_general} general skills. Quality > quantity.
- Must appear in {min_general_failures}+ different tasks to be general.
- General skills must avoid task-specific references.
- SPECIFIC and ACTIONABLE — concrete procedures, not generic advice.
- Prefer UPDATE over NEW.
- DELETE skills that are too narrow or no longer useful."""
