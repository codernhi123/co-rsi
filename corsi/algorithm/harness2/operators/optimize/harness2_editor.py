# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness^2 Editor OptimizeOperator: applies structured edits + optional autotrigger under ScopeGuard."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from corsi.algorithm.harness2.surface import autotrigger_missing_skills, decode_text_files
from corsi.orchestration.operator.optimize.llm_patch_mutator import LLMPatchMutator


def _decode_plan(raw_plan: Any) -> dict[str, Any]:
    if isinstance(raw_plan, dict):
        return raw_plan
    if isinstance(raw_plan, str) and raw_plan.strip():
        try:
            parsed = json.loads(raw_plan)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return {}
    return {}


def _snapshot_text_from_candidate(candidate: Any) -> dict[str, str]:
    list_paths = getattr(candidate, "list_paths", None)
    read_bytes = getattr(candidate, "read_bytes", None)
    if callable(list_paths) and callable(read_bytes):
        raw_map: dict[str, bytes] = {}
        for path in list_paths():
            raw_map[path] = read_bytes(path)
        return decode_text_files(raw_map)
    raw_files = getattr(candidate, "files", None) or {}
    return decode_text_files(raw_files)


class Harness2Editor(LLMPatchMutator):
    """Managed OptimizeOperator materializing Harness^2 Propose/Compose/Consolidate edits."""

    implementation_dependencies = (
        *LLMPatchMutator.implementation_dependencies,
        autotrigger_missing_skills,
        decode_text_files,
    )
    method_instructions = (
        "Apply the Harness^2 edit plan strictly within editable Scope paths. "
        "Keep always-on instructions concise, prefer on-demand skills with trigger lines and helper scripts, "
        "preserve user-requested deliverable shapes, and never mention hidden graders or scores."
    )
    train_only_context = True

    def optimize(self, candidate: Any, diagnosis: Any, ctx: Any) -> None:
        plan = _decode_plan(getattr(diagnosis, "plan", None))
        if plan.get("keep_base") is True:
            if ctx.record is not None:
                ctx.record("harness2-editor-keep-base", {"notes": str(plan.get("notes") or "")[:600]})
            return

        if plan.get("mode") == "apply_edits":
            self._apply_structured_edits(candidate, plan, ctx)
            return

        super().optimize(candidate, diagnosis, ctx)

    @staticmethod
    def _apply_structured_edits(candidate: Any, plan: dict[str, Any], ctx: Any) -> None:
        writes = plan.get("writes") or {}
        deletes = plan.get("deletes") or ()
        applied_writes: list[str] = []
        applied_deletes: list[str] = []
        existing_paths = set(_snapshot_text_from_candidate(candidate))

        for path in sorted(writes):
            content = writes.get(path)
            if isinstance(content, str):
                candidate.write_bytes(path, content.encode("utf-8"))
                applied_writes.append(path)

        for path in sorted(deletes):
            if isinstance(path, str) and path not in writes and path in existing_paths:
                candidate.delete(path)
                applied_deletes.append(path)

        inputs = getattr(ctx, "inputs", None) or {}
        editor_opts = inputs.get("harness2_editor") if isinstance(inputs, Mapping) else {}
        repaired_skills: list[str] = []
        if isinstance(editor_opts, Mapping) and bool(editor_opts.get("autotrigger_skills", True)) and applied_writes:
            editable = list(editor_opts.get("editable_paths") or ())
            patterns = list(editor_opts.get("editable_patterns") or ())
            readonly_patterns = list(editor_opts.get("readonly_patterns") or ())
            no_access_patterns = list(editor_opts.get("no_access_patterns") or ())
            max_chars = int(editor_opts.get("always_on_max_chars", 24000))
            current_files = _snapshot_text_from_candidate(candidate)
            for path in applied_writes:
                current_files[path] = str(writes.get(path, ""))
            for path in applied_deletes:
                current_files.pop(path, None)
            extra_writes, repaired_skills = autotrigger_missing_skills(
                current_files,
                editable,
                editable_patterns=patterns,
                readonly_patterns=readonly_patterns,
                no_access_patterns=no_access_patterns,
                changed_paths=applied_writes,
                always_on_max_chars=max_chars,
            )
            for path, content in sorted(extra_writes.items()):
                candidate.write_bytes(path, content.encode("utf-8"))
                if path not in applied_writes:
                    applied_writes.append(path)

        if ctx.record is not None:
            ctx.record(
                "harness2-editor-applied",
                {
                    "writes": applied_writes,
                    "deletes": applied_deletes,
                    "auto_triggered_skills": repaired_skills,
                },
            )
