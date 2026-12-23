# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Existing-file staging through CandidateWorkspace, without a checkout handle.

This bridge is not a OptimizeOperator: external Worker metering must be supplied
by the substrate before it can be enabled in a formal Recipe.
"""

from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.worker.workspace.staging import ScopeSpec, scope_guard, tree
from corsi.contracts.models import FileAccess, validate_relative_path
from corsi.substrate.metering.external_usage import usage_is_complete


def edit_candidate(candidate, worker, instruction, *, allow_create_delete=False, scope=None):
    """Stage visible bytes, validate the actual diff, then write via capability.

    When allow_create_delete is False (default), only the existing system prompt
    may change. All validation and usage checks precede writeback. A write failure
    propagates; the caller must discard the entire candidate attempt (this function
    does not promise a transaction).
    """
    paths = tuple(candidate.list_paths())
    if len(set(paths)) != len(paths):
        raise ValueError("Duplicate candidate paths")
    before, editable, readonly = {}, [], []
    for name in paths:
        validate_relative_path(name)
        access = candidate.access(name)
        if access not in (FileAccess.EDITABLE, FileAccess.READONLY):
            raise ValueError("Candidate listed a non-visible path")
        content = candidate.read_bytes(name)
        if not isinstance(content, bytes):
            raise TypeError("Candidate contents must be bytes")
        before[name] = content
        (editable if access == FileAccess.EDITABLE else readonly).append(name)
    if not allow_create_delete and editable != ["prompts/system.md"]:
        raise ValueError("Agent integration only edits existing prompts/system.md")
    effective_scope = scope if scope is not None else ScopeSpec(editable, readonly, [])
    guard = scope_guard(effective_scope)
    start = len(worker.records)
    with TemporaryDirectory(prefix="corsi-capability-edit-") as temporary:
        root = Path(temporary)
        for name, content in before.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        if tree(root) != before:
            raise ValueError("Candidate paths cannot be represented without aliases")
        if allow_create_delete:
            worker.edit(root, instruction, effective_scope, allow_create_delete=True)
        else:
            worker.edit(root, instruction, effective_scope)
        records = worker.records[start:]
        if not records or any(
            record.get("error")
            or not record.get("execution_completed")
            or not record.get("committed")
            or not usage_is_complete(record.get("usage"))
            for record in records
        ):
            raise ValueError("Worker execution or billing is incomplete")
        after = tree(root)
        if not allow_create_delete and set(after) != set(before):
            raise ValueError("Agent integration cannot add or delete files")
        deleted = tuple(sorted(set(before) - set(after)))
        changed = tuple(name for name in sorted(after) if before.get(name) != after[name])
        for name in (*deleted, *changed):
            if (name in editable) if not allow_create_delete else (guard.resolve(name) == "editable"):
                continue
            raise ValueError("Worker changed a readonly file")
        if tuple(candidate.list_paths()) != paths or any(
            candidate.read_bytes(name) != content for name, content in before.items()
        ):
            raise ValueError("Candidate changed concurrently")
        for name in deleted:
            if candidate.access(name) != FileAccess.EDITABLE:
                raise ValueError("Candidate permission changed")
            candidate.delete(name)
        for name in changed:
            if candidate.access(name) != FileAccess.EDITABLE:
                raise ValueError("Candidate permission changed")
            candidate.write_bytes(name, after[name])
        return tuple(sorted(set(deleted) | set(changed)))
