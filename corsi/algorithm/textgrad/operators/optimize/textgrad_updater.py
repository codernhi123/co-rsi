# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""TextGrad Optimize operator executing Textual Gradient Descent (TGD) updates."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from corsi.algorithm.textgrad import prompt_templates
from corsi.algorithm.textgrad.config import DEFAULT_VARIABLE_TAGS, PLAN
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, EditReceipt, EditTask, validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.worker_capability import invoke_worker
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


def _parse_plan(diagnosis) -> dict[str, Any]:
    raw = getattr(diagnosis, "summary", None)
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidOperatorOutput("TextGradOptimizer requires a JSON gradient plan in DiagnosisReport")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise InvalidOperatorOutput(f"Invalid TextGrad gradient plan JSON: {exc}") from None
    if not isinstance(parsed, dict) or parsed.get("schema") != PLAN:
        raise InvalidOperatorOutput(f"TextGradOptimizer requires diagnosis schema {PLAN!r}")
    variables = parsed.get("variables")
    if not isinstance(variables, dict):
        raise InvalidOperatorOutput("TextGrad gradient plan is missing 'variables' mapping")
    return parsed


def _parse_retry_hint(start_tag: str, end_tag: str) -> str:
    return (
        f"Your previous response did not contain valid tags. "
        f"Return ONLY the nonempty improved variable enclosed between {start_tag} and {end_tag}."
    )


class TextGradOptimizer(OptimizeOperator):
    """Apply Textual Gradient Descent (TGD) updates to editable UTF-8 text variable files."""

    implementation_dependencies = (prompt_templates,)
    required_capabilities = ("model",)
    metering = "gateway"
    retry_safe = False
    train_only_context = True
    required_plan_format = PLAN

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config or {},
            dict(
                objective="Improve reusable task-solving prompts using textual gradients.",
                optimization_object=None,
            ),
        )
        text(result.get("objective"), "objective")
        result["optimization_object"] = _normalize_optimization_object(result.get("optimization_object"))
        return result

    def __init__(
        self,
        objective: str = "Improve reusable task-solving prompts using textual gradients.",
        optimization_object: dict | None = None,
    ):
        self.objective = objective
        self.optimization_object = optimization_object

    def _allowed_path(self, candidate, path: str) -> None:
        validate_relative_path(path)
        if self.optimization_object is not None and path not in (self.optimization_object.get("paths") or ()):
            raise InvalidOperatorOutput(f"Target path {path!r} is outside configured optimization_object")
        if candidate.access(path) != "editable":
            raise InvalidOperatorOutput(f"Target path {path!r} is not editable under Scope")

    def edit(self, workspace, request, ctx):
        if isinstance(request, EditTask):
            feedback = "\n".join(request.feedback)
            summary = f"{request.instruction}\n{feedback}".strip()
            diagnosis = DiagnosisReport(parent_snapshot_id=workspace.parent_id, summary=summary)
            notes = dict(request.stage_notes or {})
        else:
            diagnosis = request
            notes = {}
        self.optimize(workspace, diagnosis, ctx, stage_notes=notes)
        return EditReceipt(summary=diagnosis.summary[:200])

    def optimize(self, candidate, diagnosis, ctx, *, stage_notes=None):
        plan = _parse_plan(diagnosis)
        variables = plan.get("variables") or {}
        raw_inputs = stage_notes if stage_notes is not None else getattr(ctx, "inputs", None)
        tg_cfg = raw_inputs.get("textgrad") if isinstance(raw_inputs, Mapping) else {}
        if not isinstance(tg_cfg, Mapping):
            tg_cfg = {}

        tags = tg_cfg.get("new_variable_tags") or list(DEFAULT_VARIABLE_TAGS)
        start_tag, end_tag = str(tags[0]), str(tags[1])
        constraints = list(tg_cfg.get("constraints") or ())
        in_context_examples = list(tg_cfg.get("in_context_examples") or ())
        max_retries = int(tg_cfg.get("max_parse_retries", 2))
        momentum_map = tg_cfg.get("momentum_history") or {}
        grad_mem_map = tg_cfg.get("gradient_memory_history") or {}

        system_prompt = prompt_templates.build_tgd_system_prompt(start_tag, end_tag)

        for v_idx, (path, entry) in enumerate(sorted(variables.items())):
            if not isinstance(entry, Mapping):
                continue
            self._allowed_path(candidate, path)
            grad_context = str(entry.get("aggregated_gradient_context") or "").strip()
            if not grad_context:
                continue

            current_bytes = candidate.read_bytes(path)
            current_text = current_bytes.decode("utf-8")
            role_desc = str(entry.get("role_description") or "text variable")
            past_values = list(momentum_map.get(path) or ()) if isinstance(momentum_map, Mapping) else []
            grad_memory = list(grad_mem_map.get(path) or ()) if isinstance(grad_mem_map, Mapping) else []

            user_prompt = prompt_templates.build_tgd_user_prompt(
                variable_desc=role_desc,
                variable_value=current_text,
                variable_grad=grad_context,
                start_tag=start_tag,
                end_tag=end_tag,
                constraints=constraints,
                in_context_examples=in_context_examples,
                past_values=past_values,
                gradient_memory=grad_memory,
            )

            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ]
            extracted: str | None = None
            for retry_idx in range(max_retries + 1):
                suffix = "" if retry_idx == 0 else f"-retry-{retry_idx}"
                if ctx.record is not None:
                    ctx.record(
                        f"textgrad-step-v{v_idx}-input{suffix}",
                        {"path": path, "messages": messages},
                    )
                raw_reply, _ = invoke_worker(
                    ctx,
                    f"textgrad-step-v{v_idx}-response{suffix}",
                    messages=messages,
                    error_artifact=f"textgrad-step-v{v_idx}-error{suffix}",
                )
                extracted = prompt_templates.extract_improved_variable(raw_reply, start_tag, end_tag)
                if extracted is not None and "\0" not in extracted:
                    break
                if retry_idx < max_retries:
                    messages = [
                        *messages,
                        {"role": "assistant", "content": raw_reply},
                        {"role": "user", "content": _parse_retry_hint(start_tag, end_tag)},
                    ]

            if extracted is None or "\0" in extracted:
                if ctx.record is not None:
                    ctx.record(
                        f"textgrad-step-v{v_idx}-parse-failed",
                        {"path": path, "attempts": max_retries + 1},
                    )
                continue

            if ctx.record is not None:
                ctx.record(
                    f"textgrad-step-v{v_idx}-parsed",
                    {"path": path, "variable": extracted},
                )
            current_norm = current_text.replace("\r\n", "\n").strip()
            new_norm = extracted.replace("\r\n", "\n").strip()
            if new_norm != current_norm:
                trailing = "\n" if current_bytes.endswith(b"\n") else ""
                candidate.write_bytes(path, (extracted + trailing).encode("utf-8"))
