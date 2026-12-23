# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Faithful prompt templates ported from facebookresearch/Hyperagents (DGM-H)."""

# Ported from utils/gl_utils.py::get_readme_description
SYSTEM_OVERVIEW = (
    "# Self-Improving AI\n"
    "\n"
    "This system is designed to automatically produce agents for solving downstream tasks. "
    "The system iteratively improves the generated agents through code editing. To enable "
    "continuous improvement, the system should look at its code repository and the provided "
    "path to previously generated agents and their evaluation results, and then edit and "
    "enhance its own mechanisms for generating agents. This process creates a recursive loop "
    "of self-improvement."
)

# Ported from meta_agent.py::MetaAgent.forward (initial minimal instruction)
INITIAL_META_AGENT_INSTRUCTION = """Modify any part of the codebase at `{repo_path}`."""

META_AGENT_SYSTEM_TEMPLATE = (
    "{system_overview}\n"
    "\n"
    "# Active Meta Agent Strategy (Self-Referential)\n"
    "----- Meta Agent Strategy Start -----\n"
    "{meta_agent_strategy}\n"
    "----- Meta Agent Strategy End -----\n"
    "\n"
    "# Metacognitive Self-Modification Rules\n"
    "{metacognitive_rules}\n"
    "\n"
    "# Current Hyperagent Workspace & Ancestor Diffs\n"
    "----- Hyperagent Codebase Start -----\n"
    "{code}\n"
    "----- Hyperagent Codebase End -----\n"
    "\n"
    "Your task is to analyze the current hyperagent workspace and past Train evaluation history, "
    "and produce a concrete, actionable modification plan for the next generation hyperagent.\n"
    "Respond ONLY with a JSON object enclosed in ```json ... ``` using this schema:\n"
    "```json\n"
    "{{\n"
    '    "analysis": "Summary of strengths, failure patterns, and archive trends observed '
    'from Train evaluations.",\n'
    '    "task_agent_plan": "Concrete edits to improve task-solving behavior in the task '
    'agent files.",\n'
    '    "meta_agent_plan": "Concrete edits to improve the meta agent strategy, diagnostic '
    'procedure, or persistent memory (empty string if unchanged or disallowed).",\n'
    '    "implementation_plan": "Exact step-by-step file modification instructions to apply '
    'cleanly in one patch."\n'
    "}}\n"
    "```"
)

METACOGNITIVE_RULES_SELFIMPROVE = (
    "- You are acting as the Meta Agent inside a self-referential Hyperagent (DGM-H).\n"
    "- You may modify BOTH the task agent files AND the meta agent files ({meta_paths}) "
    "within the allowed editable workspace.\n"
    "- Improving the meta agent files lets future generations inherit better diagnostic "
    "workflows, persistent memory, performance tracking, and self-improvement heuristics.\n"
    "- Never assume access to Validation or Test feedback; rely strictly on Train evaluation "
    "history."
)

METACOGNITIVE_RULES_FIXED_META = (
    "- Baseline mode `no_selfimprove` is active: the meta agent is fixed to its initial "
    "implementation.\n"
    "- Modify ONLY the task agent files. Do NOT modify any meta agent files ({meta_paths}).\n"
    "- Never assume access to Validation or Test feedback; rely strictly on Train evaluation "
    "history."
)

META_AGENT_USER_TEMPLATE = """# Meta Agent Invocation Context
- Repository Path: `{repo_path}`
- Parent Snapshot ID: `{parent_id}`
- Remaining Evolution Iterations (`iterations_left`): {iterations_left}
- Archive Visibility Mode: {archive_mode}
- Editable Meta Agent Paths: {meta_paths}

# Past Generations & Train Evaluation Archive
----- Archive Evaluations Start -----
{archive_summary}
----- Archive Evaluations End -----

# Parent Train Evaluation Evidence
----- Parent Train Evidence Start -----
{train_evidence}
----- Parent Train Evidence End -----

Execute the active meta agent strategy and produce the JSON modification plan for this generation."""
