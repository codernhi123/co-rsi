# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Fixed instructions for AHE candidate editing and manifest delivery."""

import json
from string import Template

from library.algorithms.ahe.operators.optimize.workspace_protocol import (
    MAX_WORKSPACE_ACTIONS,
    WORKSPACE_ACTION_EXAMPLES,
)

_MANIFEST_TEMPLATE = Template("""[AHE: evolve]
Inspect the declared harness and make evidence-backed general improvements. Use the previous
change verdicts to KEEP, IMPROVE or ROLLBACK prior changes; rollback is your later edit, never
automatic. When done, $delivery:
{"failure_evidence":["task and trace evidence"],"root_cause":"why", "targeted_fix":"what changed",
 "changes":[{"path":"relative/file", "fix_tasks":["task-id"], "risk_tasks":["task-id"]}]}
List every added, modified or deleted file and no untouched paths. Predict categorical passing
flips, not merely score gains. Files remain subject to the platform Editable Scope.
""")

AHE_MANIFEST_INSTRUCTIONS = _MANIFEST_TEMPLATE.substitute(
    delivery="return a final <MANIFEST> JSON </MANIFEST>, with nothing after it",
)

_WORKSPACE_TEMPLATE = Template("""
Return one JSON object per turn. Use {"actions":[...],"note":"brief plan or progress"}
or {"manifest":{...}} when your edits are complete. If both are present, actions
must succeed before the manifest is considered. Do not wrap JSON in Markdown.
At most $max_actions actions per turn. The next request shows only this turn's results,
your brief note and changed paths. Use the exact paths in the inventory.
Search or read targeted lines, then patch promptly. Keep a short note of the
relevant file, line region and next step. Avoid repeating directory listings.
Use search for a function name rather than repeatedly reading the beginning of a file.
Use next_start to advance a read. Aim for one tractable change grounded in the evidence.
Save the last round for the manifest.
Actions:
$actions
Use the manifest schema below for the manifest object.
""")

WORKSPACE_PROTOCOL = _WORKSPACE_TEMPLATE.substitute(
    max_actions=MAX_WORKSPACE_ACTIONS,
    actions="\n".join(
        "- " + json.dumps(dict(op=op, **fields), separators=(",", ":"))
        for op, fields in WORKSPACE_ACTION_EXAMPLES.items()
    ),
)
WORKSPACE_MANIFEST_INSTRUCTIONS = (
    WORKSPACE_PROTOCOL
    + _MANIFEST_TEMPLATE.substitute(
        delivery="put this object inside the manifest field",
    ).strip()
)

WORKSPACE_STATE_HEADER = "\n\nWorkspace state:\n"
WORKSPACE_CONTINUE = "Inspect only what your next patch needs."
WORKSPACE_FINALIZE = "Return the final manifest now."
WORKSPACE_INVALID_REPLY = "Return valid JSON with actions or a manifest."

NATIVE_AHE_TASK = (
    "Improve the supplied Harness using the objective and diagnosis. "
    """The editor receives the candidate files and their Scope separately.

## Platform delivery rules

{platform_rules}

## Objective

USER OBJECTIVE:
{objective}

## Workspace permissions

Editable paths or patterns: {editable_paths}
Read-only paths or patterns: {readonly_paths}

List workspace paths and read only the files needed for the diagnosis and edit.

## Evidence

Use the diagnosis to ground each change.
For grading-output changes, trace the observed execution fields to the artifact
submitted for grading. Target that path and preserve the transport protocol.

DIAGNOSIS:
{diagnosis}

## Delivery

Deliver the edited candidate files through the editor. Describe the changes in the final manifest.

{manifest_instructions}
"""
)
