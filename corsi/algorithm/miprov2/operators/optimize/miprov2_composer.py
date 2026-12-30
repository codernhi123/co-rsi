# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deterministic MIPROv2 Optimize operator composing (instruction, few-shot demos) into prompt files."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from corsi.algorithm.miprov2 import demos
from corsi.algorithm.miprov2.config import DEFAULT_DEMO_HEADER, PLAN
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, EditReceipt, EditTask, validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.configuration import ConfigurationError, fields, text

_ALLOWED_OBJECT_KINDS = frozenset(("instruction", "text"))


def _normalize_optimization_object(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ConfigurationError("optimization_object", "Expected a mapping")
    parsed = fields(value, {}, ("kind", "paths"))
    kind = parsed.get("kind")
    if kind not in _ALLOWED_OBJECT_KINDS:
        raise ConfigurationError("optimization_object.kind", f"Expected one of {sorted(_ALLOWED_OBJECT_KINDS)}")
    paths = parsed.get("paths")
    if not isinstance(paths, list) or not paths:
        raise ConfigurationError("optimization_object.paths", "Expected a nonempty list of relative paths")
    cleaned: list[str] = []
    for item in paths:
        if not isinstance(item, str) or not item:
            raise ConfigurationError("optimization_object.paths", "Each path must be a nonempty string")
        validate_relative_path(item)
        if item not in cleaned:
            cleaned.append(item)
    return {"kind": kind, "paths": cleaned}


def _parse_compose_plan(diagnosis) -> dict[str, Any]:
    raw = getattr(diagnosis, "summary", None)
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidOperatorOutput("MIPROv2PromptComposer requires JSON composition plan in DiagnosisReport")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InvalidOperatorOutput(f"Invalid MIPROv2 composition plan JSON: {exc}") from None
    if not isinstance(parsed, dict) or parsed.get("schema") != PLAN or parsed.get("mode") != "compose":
        raise InvalidOperatorOutput(f"MIPROv2PromptComposer requires schema {PLAN!r} with mode 'compose'")
    file_specs = parsed.get("files")
    if not isinstance(file_specs, dict) or not file_specs:
        raise InvalidOperatorOutput("MIPROv2 composition plan must include a nonempty 'files' mapping")
    return parsed


class MIPROv2PromptComposer(OptimizeOperator):
    """Deterministically compose selected (instruction, demo_set) pairs into editable prompt files."""

    implementation_dependencies = (demos,)
    retry_safe = True
    required_capabilities = ()
    train_only_context = True
    required_plan_format = PLAN

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config or {},
            dict(
                objective="Jointly optimize prompt instructions and few-shot demonstrations via MIPROv2.",
                optimization_object=None,
            ),
        )
        text(result.get("objective"), "objective")
        result["optimization_object"] = _normalize_optimization_object(result.get("optimization_object"))
        return result

    def __init__(
        self,
        objective: str = "Jointly optimize prompt instructions and few-shot demonstrations via MIPROv2.",
        optimization_object: dict | None = None,
    ) -> None:
        self.objective = objective
        self.optimization_object = optimization_object

    def _check_path(self, candidate, path: str) -> None:
        validate_relative_path(path)
        if self.optimization_object is not None and path not in (self.optimization_object.get("paths") or ()):
            raise InvalidOperatorOutput(f"Target path {path!r} is outside configured optimization_object")
        if candidate.access(path) != "editable":
            raise InvalidOperatorOutput(f"Target path {path!r} is not editable under Scope")

    def edit(self, workspace, request, ctx):
        if isinstance(request, EditTask):
            diagnosis = DiagnosisReport(parent_snapshot_id=workspace.parent_id, summary=request.instruction)
        else:
            diagnosis = request
        self.optimize(workspace, diagnosis, ctx)
        return EditReceipt(summary=diagnosis.summary[:200])

    def optimize(self, candidate, diagnosis, ctx):
        plan = _parse_compose_plan(diagnosis)
        file_specs = plan.get("files") or {}
        written: list[str] = []

        for path, spec in sorted(file_specs.items()):
            if not isinstance(spec, Mapping):
                raise InvalidOperatorOutput(f"Invalid composition entry for {path!r}")
            self._check_path(candidate, path)
            instruction = str(spec.get("instruction") or "").strip()
            if not instruction:
                raise InvalidOperatorOutput(f"Instruction text for {path!r} must be nonempty")
            raw_demos = spec.get("demos")
            demo_list = [] if raw_demos is None else raw_demos
            if not isinstance(demo_list, list):
                raise InvalidOperatorOutput(f"Demo list for {path!r} must be a list")
            header = str(spec.get("header") or DEFAULT_DEMO_HEADER)
            max_chars = int(spec.get("max_chars", 12000))
            rendered = demos.compose_prompt_with_demos(
                instruction,
                demo_list,
                header=header,
                max_chars=max_chars,
            )
            candidate.write_bytes(path, rendered.encode("utf-8"))
            written.append(path)

        if ctx.record is not None:
            ctx.record(
                "miprov2-composed",
                {
                    "combo": plan.get("combo"),
                    "paths": written,
                    "demo_counts": {
                        path: len((file_specs.get(path) or {}).get("demos") or ()) for path in written
                    },
                },
            )
