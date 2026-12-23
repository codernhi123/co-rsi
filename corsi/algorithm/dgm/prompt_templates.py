# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Faithful prompt templates adapted from Darwin Gödel Machine (arXiv:2505.22954).

Adapted from https://github.com/jennyzzt/dgm (Apache-2.0):
- prompts/self_improvement_prompt.py
- prompts/diagnose_improvement_prompt.py

Private test patches and answer patches are omitted to preserve CO-RSI's
Train/Validation/Test feedback isolation contract.
"""

_JSON_FORMAT_HEADER = (
    "Respond precisely in the following format including the JSON start and end markers:\n"
    "\n"
    "```json\n"
    "<JSON>\n"
    "```\n"
    "\n"
    "In <JSON>, provide a JSON response with the following fields:\n"
)

_JSON_FORMAT_FOOTER = (
    "\n"
    "Your response will be automatically parsed, so ensure that the string response is precisely "
    "in the correct format. Do NOT include the `<JSON>` tag in your output."
)

_META_JSON_FIELDS = (
    '- "potential_improvements": Identify potential improvements to the candidate agent\'s system. '
    "All necessary dependencies and environment setup have already been handled, "
    "so do not focus on these aspects.\n"
    '- "improvement_proposal": Choose ONE high-impact improvement from the identified potential '
    "improvements and describe it in detail. This should be a focused and comprehensive plan "
    "to enhance the agent's overall ability.\n"
    '- "implementation_suggestion": Referring to the candidate implementation, think critically '
    "about what feature, prompt, skill, or tool could be added or improved to best implement "
    "the proposed improvement.\n"
    '- "problem_description": Phrase the improvement proposal and implementation suggestion as a '
    "clear engineering issue description so that an engineer viewing the issue and the workspace "
    "can implement it cleanly.\n"
)

DIAGNOSE_SYSTEM_MESSAGE = (
    "Here is the current implementation of the candidate agent "
    "(visible workspace files and ancestor patches).\n"
    "\n"
    "# Candidate Implementation\n"
    "----- Candidate Implementation Start -----\n"
    "{code}\n"
    "----- Candidate Implementation End -----\n"
    "\n"
    "Your task is to identify ONE detailed plan that would improve the agent's general "
    "task-solving ability. The improvement should not be specific to any particular task, "
    "issue, or repository."
)

DIAGNOSE_PROMPT = (
    "Here is the Train-split execution evidence for the candidate agent trying to solve a task "
    "and failing or underperforming.\n"
    "\n"
    "# Agent Running Log & Public Evidence\n"
    "----- Agent Running Log Start -----\n"
    "{train_evidence}\n"
    "----- Agent Running Log End -----\n"
    "\n"
    "# Task Context\n"
    "The task that the agent tried to solve (public Train input only).\n"
    "----- Task Context Start -----\n"
    "{task_context}\n"
    "----- Task Context End -----\n"
    "\n"
    + _JSON_FORMAT_HEADER
    + '- "log_summarization": Analyze the above logs and summarize how the agent tried to solve '
    "the task. Note which tools/steps and how they are used, the agent's problem-solving "
    "approach, and any issues encountered.\n"
    '- "potential_improvements": Identify potential improvements to the candidate agent that '
    "could enhance its general capabilities. Focus on the agent's general abilities (e.g., "
    "better instructions, workflows, or reusable tools usable across tasks) rather than "
    "task-specific fixes. All necessary dependencies and environment setup have already been "
    "handled, so do not focus on these aspects.\n"
    '- "improvement_proposal": Choose ONE high-impact improvement from the identified potential '
    "improvements and describe it in detail. This should be a focused and comprehensive plan "
    "to enhance the agent's overall ability.\n"
    '- "implementation_suggestion": Referring to the candidate implementation, think critically '
    "about what feature, prompt, skill, or tool could be added or improved to best implement "
    "the proposed improvement. If the proposed feature can be implemented by modifying the "
    "existing components, describe the modifications needed instead of suggesting a brand-new "
    "component.\n"
    '- "problem_description": Phrase the improvement proposal and implementation suggestion as a '
    "clear engineering issue description so that an engineer viewing the issue and the workspace "
    "can implement it cleanly.\n"
    + _JSON_FORMAT_FOOTER
)

DIAGNOSE_PROMPT_EMPTY_PATCHES = (
    "There are some empty patches or missing answers when attempting to solve tasks. "
    "Since the agent is stochastic, it may not always produce a valid answer or patch. "
    "Handle cases where the agent fails to generate an output/patch or produces an incomplete "
    "edit without addressing the primary problem. For example, a simple solution is to verify "
    "output completeness and ask the agent to try again before finishing.\n"
    "\n"
    + _JSON_FORMAT_HEADER
    + _META_JSON_FIELDS
    + _JSON_FORMAT_FOOTER
)

DIAGNOSE_PROMPT_STOCHASTICITY = (
    "Since the agent is stochastic, it may not produce the correct answer or patch for the "
    "given problem statement on the first try. Take into account the agent's stochastic nature "
    "and provide a solution to handle such cases. For example, one solution could be to try "
    "multiple times, perform self-verification, and select the best result. Giving previous "
    "attempts as context to the agent may also help.\n"
    "\n"
    + _JSON_FORMAT_HEADER
    + _META_JSON_FIELDS
    + _JSON_FORMAT_FOOTER
)

DIAGNOSE_PROMPT_CONTEXT_LENGTH = (
    "While the agent is attempting to solve tasks, it encounters an error due to the input "
    "being too long for the requested model. This error is likely due to the context length "
    "exceeding the model's maximum input size. Handle cases where the input is too long for "
    "the model. Handle context length gracefully only if the context window limit is approached "
    "or caught as an exception; otherwise, leave normal execution intact.\n"
    "\n"
    "<error_message>\n"
    "Input is too long for requested model / context length exceeded.\n"
    "</error_message>\n"
    "\n"
    + _JSON_FORMAT_HEADER
    + _META_JSON_FIELDS
    + _JSON_FORMAT_FOOTER
)

PROBLEM_DESCRIPTION_TEMPLATE = """# To Implement

{implementation_suggestion}

{problem_description}"""

POST_IMPROVE_SYSTEM_MESSAGE = (
    "Here is the relevant candidate implementation with the new patch applied.\n"
    "\n"
    "# Candidate Code / Resources\n"
    "----- Candidate Implementation Start -----\n"
    "{code}\n"
    "----- Candidate Implementation End -----\n"
    "\n"
    "# Applied Candidate Patch\n"
    "The edits introduced by this self-improvement attempt.\n"
    "----- Candidate Patch Start -----\n"
    "{candidate_patch}\n"
    "----- Candidate Patch End -----\n"
    "\n"
    "# Your Task\n"
    "Your task is to identify:\n"
    "1. If the candidate patch has improved the agent's general capabilities.\n"
    "2. If the candidate patch has introduced any new issues or regressions.\n"
    "\n"
    "Give a detailed analysis of the agent's performance before and after applying the patch. "
    "Focus on the impact of the patch on the agent's problem-solving capabilities and general "
    "performance."
)

POST_IMPROVE_PROMPT = (
    "Here are the Train-split logs for the candidate agent, before and after applying the patch, "
    "trying to solve the target task. Think carefully about the impact of the patch on the "
    "agent's performance.\n"
    "\n"
    "# Agent Running Log Before Patch\n"
    "----- Log Before Patch Start -----\n"
    "{before_evidence}\n"
    "----- Log Before Patch End -----\n"
    "\n"
    "# Agent Running Log After Patch\n"
    "----- Log After Patch Start -----\n"
    "{after_evidence}\n"
    "----- Log After Patch End -----\n"
    "\n"
    "# Instruction\n"
    "\n"
    + _JSON_FORMAT_HEADER
    + '- "impact": Analyze the impact of the candidate patch on the agent\'s performance. '
    "Focus on how the patch has affected the agent's problem-solving capabilities and general "
    "performance.\n"
    '- "improvements": Identify any improvements introduced by the patch that enhance the '
    "agent's capabilities.\n"
    '- "regressions": Identify any new issues or regressions introduced by the patch that '
    "affect the agent's effectiveness.\n"
    '- "score": Provide an overall score for the patch\'s impact on the agent\'s performance. '
    "This should be a numerical value between -2 and 2, where -2 indicates a significant negative "
    "impact, 0 indicates no impact, and 2 indicates a significant positive impact.\n"
    + _JSON_FORMAT_FOOTER
)

META_PROMPTS = {
    "solve_empty_patches": DIAGNOSE_PROMPT_EMPTY_PATCHES,
    "solve_stochasticity": DIAGNOSE_PROMPT_STOCHASTICITY,
    "solve_contextlength": DIAGNOSE_PROMPT_CONTEXT_LENGTH,
}
