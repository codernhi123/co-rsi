# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness^2 Editor OptimizeOperator: applies structured edits + optional autotrigger under ScopeGuard."""

from __future__ import annotations

import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

from corsi.algorithm.harness2.surface import autotrigger_missing_skills, decode_text_files
from corsi.contracts.models import DiagnosisReport, EditReceipt, EditTask
from corsi.orchestration.operator.optimize.llm_patch_mutator import LLMPatchMutator


def _decode_plan(raw_plan: Any) -> dict[str, Any]:
    if isinstance(raw_plan, Mapping):
        return dict(raw_plan)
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


def _workspace_editable_paths(workspace: Any) -> list[str]:
    list_paths = getattr(workspace, "list_paths", None)
    access = getattr(workspace, "access", None)
    if callable(list_paths) and callable(access):
        return sorted(str(path) for path in list_paths() if access(path) == "editable")
    scope = getattr(workspace, "scope", None)
    resolve = getattr(scope, "resolve", None)
    if callable(list_paths) and callable(resolve):
        out: list[str] = []
        for path in list_paths():
            resolved = resolve(path)
            val = getattr(resolved, "value", resolved)
            if val == "editable":
                out.append(str(path))
        return sorted(out)
    return []


def _parse_scope_globs(ctx_cfg: Mapping[str, Any]) -> tuple[list[str], list[str], list[str]]:
    raw_scope = ctx_cfg.get("scope")
    parsed: Mapping[str, Any] = {}
    if isinstance(raw_scope, str) and raw_scope.strip():
        try:
            loaded = json.loads(raw_scope)
            if isinstance(loaded, Mapping):
                parsed = loaded
        except ValueError:
            parsed = {}
    elif isinstance(raw_scope, Mapping):
        parsed = raw_scope

    def _globs(*keys: str) -> list[str]:
        for key in keys:
            value = parsed.get(key)
            if isinstance(value, (list, tuple)):
                return [str(item) for item in value if isinstance(item, str) and item.strip()]
        return []

    return (
        _globs("editable_globs", "editable"),
        _globs("readonly_globs", "readonly"),
        _globs("no_access_globs", "no_access"),
    )


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _parse_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return default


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

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        del base_dir
        from corsi.substrate.configuration import fields, integer, text

        result = fields(
            config,
            {"evidence_chars": 12000, "autotrigger_skills": True, "always_on_max_chars": 24000},
            ("objective",),
        )
        text(result["objective"], "objective")
        integer(result["evidence_chars"], "evidence_chars", 0)
        if not isinstance(result["autotrigger_skills"], bool):
            raise ValueError("autotrigger_skills must be a boolean")
        integer(result["always_on_max_chars"], "always_on_max_chars", 1)
        return result

    def __init__(
        self,
        objective,
        evidence_chars: int = 12000,
        autotrigger_skills: bool = True,
        always_on_max_chars: int = 24000,
    ):
        super().__init__(objective=objective, evidence_chars=evidence_chars)
        if not isinstance(autotrigger_skills, bool):
            raise ValueError("autotrigger_skills must be a boolean")
        if type(always_on_max_chars) is not int or always_on_max_chars < 1:
            raise ValueError("always_on_max_chars must be a positive integer")
        self.autotrigger_skills = autotrigger_skills
        self.always_on_max_chars = always_on_max_chars

    def edit(self, workspace: Any, request: Any, ctx: Any) -> EditReceipt:
        if isinstance(request, DiagnosisReport):
            self._optimize_with_options(workspace, request, ctx)
            return EditReceipt(summary=request.summary[:200])
        if isinstance(request, EditTask):
            notes = request.stage_notes if isinstance(request.stage_notes, Mapping) else {}
            if "plan" in notes:
                diagnosis = SimpleNamespace(
                    summary=request.instruction,
                    plan=notes.get("plan"),
                )
                self._optimize_with_options(workspace, diagnosis, ctx)
                return EditReceipt(summary=request.instruction[:200])
        return super().edit(workspace, request, ctx)

    def optimize(self, candidate: Any, diagnosis: Any, ctx: Any) -> None:
        self._optimize_with_options(candidate, diagnosis, ctx)

    def _optimize_with_options(
        self,
        candidate: Any,
        diagnosis: Any,
        ctx: Any,
    ) -> None:
        plan = _decode_plan(getattr(diagnosis, "plan", None))
        if plan.get("keep_base") is True:
            if ctx.record is not None:
                ctx.record("harness2-editor-keep-base", {"notes": str(plan.get("notes") or "")[:600]})
            return

        if plan.get("mode") == "apply_edits":
            self._apply_structured_edits(candidate, plan, ctx)
            return

        super().optimize(candidate, diagnosis, ctx)

    def _apply_structured_edits(
        self,
        candidate: Any,
        plan: dict[str, Any],
        ctx: Any,
    ) -> None:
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

        ctx_cfg = getattr(ctx, "config", None) or {}
        autotrigger = _parse_bool(ctx_cfg.get("autotrigger_skills"), self.autotrigger_skills)
        repaired_skills: list[str] = []
        if autotrigger and applied_writes:
            editable = _workspace_editable_paths(candidate)
            patterns, readonly_patterns, no_access_patterns = _parse_scope_globs(ctx_cfg)
            max_chars = _parse_int(ctx_cfg.get("always_on_max_chars"), self.always_on_max_chars)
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
