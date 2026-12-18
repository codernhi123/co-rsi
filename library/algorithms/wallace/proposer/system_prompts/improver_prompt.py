# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared fixed text blocks for Wallace RSI's harness, results, and lineage prompt sections."""

from __future__ import annotations

HARNESS_HEADER = "## {label} (node {node_id})"
PARENT_HARNESS_LABEL = "Parent harness"
SEED_HARNESS_LABEL = "Lineage root harness"
PROMPT_SECTIONS_HEADER = "### Prompt sections ({count})"
SKILLS_HEADER = "### Skills ({count})"
TOOLS_HEADER = "### Tools ({count})"
RAILS_HEADER = "### Rails ({count})"
NONE_LISTED = "(none)"
SKILL_FILE_NOT_TEXT = "(not text, {size} bytes: it cannot be shown or edited)"
SKILL_FILE_NOT_SHOWN = "({chars} characters, not shown here: read it with your read tool)"

PARENT_RESULTS_HEADER = """\
## Parent results
The counts were fixed when the parent was placed. Some are its own parent's: where a task's first one or two \
episodes agreed with its parent's count, that count was kept."""

LINEAGE_HEADER = """\
## Lineage
The parent's lineage, oldest first and the parent last. Each block holds the node's results on the tasks it lists \
and, except for the seed, what made it: the hypothesis its draw started from (claims about what was wrong with its \
parent, which is not always the node above it here), its explanation (how its change tried to fix that, and why), \
and the diff of the changed files against the node above it."""

EPISODE_COUNT = "passed {passes} of {episodes} episodes"
NO_EPISODES = "no result (not run, or every episode ended in an error)"

NO_DIFF = "(no diff recorded)"
ROOT_NO_DIFF = "(a lineage root: no node above it to diff against)"

LINEAGE_TRIMMED = """\
## Lineage trimmed
The {count} oldest nodes of the lineage ({nodes}) did not fit in the prompt and are left out. The lineage below \
starts at a later node."""

CUT_MARKER = "\n...[{omitted} characters cut]...\n"
