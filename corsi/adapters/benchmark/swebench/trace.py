# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Validate SWE-bench scoring evidence and extract the matched task trace."""

from corsi.contracts.trace_evidence import artifact_refs, git_patch_reference, scored_execution, trace_observations


def is_grade_artifact(path):
    return path.startswith("grading-evidence/") and "/swebench-grades/" in path


_is_grade_artifact = is_grade_artifact


def scored_trace(item, *, backend, content_id, private_grade=False):
    """Read one scored task's output and distinguish missing evidence from 0."""
    execution, grade = scored_execution(item)
    if execution is None:
        return None
    output = execution["output"]
    if (
        output.get("task_id") != item["task_id"]
        or output.get("content_id") != content_id
        or any(output.get(key) != item[key] for key in ("repetition", "snapshot_id"))
    ):
        raise ValueError("Scored trace and task identity differ")
    patch = output.get("model_patch")
    score = item.get("scores", {}).get("resolved")
    if not isinstance(patch, str) or type(score) not in (float, int) or score not in (0, 1):
        return None
    patch_ref = git_patch_reference(execution)
    if patch_ref is None:
        return None
    traces = [ref for ref in artifact_refs(execution, "agent-outputs/") if ref != patch_ref]
    grades = [ref for ref in (grade or {}).get("artifacts", ()) if is_grade_artifact(ref["path"])]
    if len(traces) != 1 or (private_grade and len(grades) != 1):
        return None
    return dict(
        snapshot_id=item["snapshot_id"],
        resolved=score,
        trace=traces[0],
        grade=grades[0] if private_grade else None,
        patch_empty=not patch.strip(),
        patch_sha256=patch_ref["sha256"],
        **trace_observations(output.get("trace"), backend),
    )
