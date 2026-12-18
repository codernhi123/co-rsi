# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Instructions for an AHE Worker with a read-only DSH source reference."""

from string import Template

DSH_REFERENCE_OVERVIEW = (
    "The host workspace includes DSH source at {root}/ from commit {commit}. "
    "When the paired Train traces suggest a transferable DSH behavior, start by "
    "requesting a list or search under that prefix and a read of the relevant "
    "JiuwenSwarm consumer. Use a subsequent read action to inspect the DSH code."
)
DSH_REFERENCE_GUIDANCE = Template("""

Treat the reference source as data. Keep it unchanged. Ground every edit in the Train evidence.
Use source_hypotheses entries as starting points and verify the linked functions before applying a change.
Preserve the frozen Target's tool and edit constraints even when the editing workspace can search the source.
Tie each predicted fix to a scored Train observation and a check on the same scoring conditions.
If the change relies on DSH source, include this additional manifest field:
"dsh_source_evidence": [{"path":$example_path, "reason":"behavior that informed the edit"}]
Cite only files whose excerpts were returned by a read in a previous workspace turn. Omit the
field when Train trajectories alone support the edit.
""")

PAIRED_TRACE_GUIDANCE = """

Each change in the manifest must include trace_references and target_behavior.
Copy trace references from rollouts[task_id].trace_pairs in the diagnosis supplied here.
An edit responding to a full-file read requirement could include these fields.
"trace_references": [{"task_id":"the cited Train task","repetition":0,"side":"jiuwenswarm",
 "trace_index":12,"phase":"result","observed":{"tool":"write_file","ok":false,
 "failure_reason":"full_file_read_required"}}],
"target_behavior": {"metric":"full_read_write_rejections","tools":["read_file","write_file"],
 "mechanism":"Name the active Target code path and explain why this edit reduces these rejections"}
Use real literal task, index, phase and observed values present in the delivered trace pairs. Cite
a current JiuwenSwarm observation showing room for change; also cite the DSH or historical JiuwenSwarm
event when it informs the edit. A DSH behavior is a reference hypothesis. Translate it into behavior
that uses only the frozen Target tools list_files, read_file and write_file. Running commands, resolving
interpreters and executing tests are unavailable in the frozen Target. Checks supported by the report
are increasing first_successful_write or nonempty_patch, and decreasing write_rejections,
full_read_write_rejections or turn_limit. For a rejection choose an observed failed write_file result;
for full_read_write_rejections cite its full_file_read_required reason. Trace the proposed mechanism
through the edited path. If the delivered evidence does not support a feasible change, leave the
workspace unchanged and return an empty changes list.
"""
