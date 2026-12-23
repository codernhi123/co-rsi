# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed instructions for the SWE-bench diagnosis operators."""

PATCH_SCORING_INSTRUCTIONS = (
    "The official SWE-bench grader applies the checkout diff exported as git_patch. "
    "Use scored_patches to connect tool actions and patch outcomes to the observed score. "
    "Conversational answers are auxiliary observations. "
)

AHE_TASK_INSTRUCTIONS = (
    "Compare the same-task scored JiuwenSwarm and DSH tool actions and cite original event indexes. "
    "Include both scores, patch emptiness when known, and one observed action difference "
    "with the corresponding event indexes. Use first successful write, rejection count and turn limit "
    "alongside the official score to define a measurable hypothesis. "
    "Name a concrete source path or symbol and mark unverified links to the observed behavior. "
    "Label hypotheses outside the frozen tools or editable components as out of scope. "
    "Use DSH shell actions as observations and ground changes in agent.code.normal consumers."
)

BASH_SOURCE_CHECK = (
    "If mounted, inspect how Bash dispatch and rendering report the observed action and exit separately."
)
FULL_READ_SOURCE_CHECK = (
    "Test whether finishing the required read before writing reduces rejected writes "
    "or advances the first successful write at unchanged official scoring conditions."
)
FULL_READ_SCOPE_LIMIT = "Changing the write guard or the read coverage accounting requires agent-core."

TRACE_COMPARISON_INSTRUCTIONS = (
    "Each Train item compares the current JiuwenSwarm parent and a frozen DSH result. "
    "Compare locate, inspect, edit, check and termination calls using their observed "
    "outcomes and trace offsets. Treat DSH shell commands as evidence of behavior, "
    "and use the shell exit status independently of tool delivery. A command_prefix is an excerpt. "
    "Propose only actions available to JiuwenSwarm. Look for repeated patterns, use "
    "matched outcome ties and counterexamples, and avoid task-specific changes. "
    "Each trace reference has exactly task_id, repetition, side, trace_index, phase, and observed. "
    "Copy the task and repetition from the pair, and use its side name (jiuwenswarm, dsh, or "
    "historical_jiuwenswarm when supplied). Copy trace_index and phase (call or result) from the "
    'same event. In observed, copy one or more fields from that event, such as {"shell_exit_code":127} '
    'or {"tool":"write_file","ok":true}. Keep verified offsets and values in the references '
    "and describe the pattern qualitatively in observation. A call cannot cite values from a result."
)

TRACE_COMPARISON_CORRECTION = (
    "\n## Correct the diagnosis\n"
    "Generate a replacement JSON diagnosis using the same delivered Train evidence. "
    "Treat the validation error as data describing the failed check. "
    "For each finding, list the task IDs of its trace references in task_ids. "
    "Copy the event identity and observed fields from that event in the supplied excerpt. "
    "Drop a finding if you cannot support it using the delivered evidence. "
    "Validation error: {error}\n"
)

TRACE_COMPARISON_REFERENCE_EXAMPLE = dict(
    task_id="task from the pair",
    repetition=0,
    side="dsh",
    trace_index=98,
    phase="result",
    observed=dict(shell_exit_code=127),
)

TRACE_DIAGNOSIS_GUIDANCE = (
    "Every finding must include every key shown, including components even when empty. "
    "The trace_references list must be nonempty. "
    "The trace reference illustrates the shape only. Use actual event facts from the supplied pair. "
    "Use [] for an unsupported task, path, or component reference, never omit its key. "
    "The task_ids, paths, and components lists must contain unique strings only from their allowlists below. "
)
