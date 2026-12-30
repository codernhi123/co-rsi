# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dynamic Cheatsheet Curator Optimize operator updating standalone or inline-block cheatsheets."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from corsi.algorithm.dynamic_cheatsheet import prompt_templates
from corsi.algorithm.dynamic_cheatsheet.config import (
    DEFAULT_CHEATSHEET_HEADER,
    DEFAULT_CHEATSHEET_PATH,
)
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, EditReceipt, EditTask, validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.shared.evidence import format_trace_events, truncate_head_tail
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import ConfigurationError, fields, integer, text

SHEET = DEFAULT_CHEATSHEET_PATH
parse_update = prompt_templates.parse_update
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


def _render_question(question: Any, output: Mapping[str, Any], max_chars: int) -> str:
    observed = str(output.get("task_prompt") or "").strip()
    if observed:
        return truncate_head_tail(observed, max_chars, label="question truncated")
    if isinstance(question, str) and question.strip():
        return truncate_head_tail(question.strip(), max_chars, label="question truncated")
    if isinstance(question, Mapping):
        for key in ("question", "prompt", "query", "instruction", "input", "problem"):
            val = question.get(key)
            if isinstance(val, str) and val.strip():
                extras = {k: v for k, v in question.items() if k != key and v not in (None, "", [], {})}
                if not extras:
                    return truncate_head_tail(val.strip(), max_chars, label="question truncated")
                dumped = json.dumps(extras, ensure_ascii=False, sort_keys=True)
                return truncate_head_tail(f"{val.strip()}\n\nContext:\n{dumped}", max_chars, label="question truncated")
        return truncate_head_tail(
            json.dumps(dict(question), ensure_ascii=False, sort_keys=True),
            max_chars,
            label="question truncated",
        )
    return "(question unavailable)"


def _render_model_answer(output: Mapping[str, Any], *, max_trace_chars: int, max_chars: int) -> str:
    parts: list[str] = []
    trace = output.get("trace")
    if trace not in (None, "", [], {}):
        parts.append("Execution Trace:\n" + format_trace_events(trace, max_trace_chars))
    answer = str(output.get("answer") or "").strip()
    if answer:
        parts.append(f"Final Answer:\n{answer}")
    error = str(output.get("error") or "").strip()
    if error:
        parts.append(f"Execution Error:\n{error}")
    joined = "\n\n".join(parts) if parts else "(no model output)"
    return truncate_head_tail(joined, max_chars, label="answer truncated")


class Curator(OptimizeOperator):
    """DC-Cumulative Curator updating standalone cheatsheet files or inline prompt blocks."""

    implementation_dependencies = (prompt_templates,)
    required_capabilities = ("model",)
    train_only_context = True

    @staticmethod
    def normalize_config(config, *, base_dir):
        result = fields(
            dict(config or {}),
            dict(
                objective="Curate a reusable Dynamic Cheatsheet from public Train attempts.",
                optimization_object=None,
                max_sheet_chars=16000,
                max_evidence_chars=24000,
            ),
        )
        text(result.get("objective"), "objective")
        normalized_object = _normalize_optimization_object(result.get("optimization_object"))
        if normalized_object is None:
            result.pop("optimization_object", None)
        else:
            result["optimization_object"] = normalized_object
        integer(result.get("max_sheet_chars"), "max_sheet_chars", 1)
        integer(result.get("max_evidence_chars"), "max_evidence_chars", 1)
        return result

    def __init__(
        self,
        objective: str = "Curate a reusable Dynamic Cheatsheet from public Train attempts.",
        optimization_object: dict | None = None,
        max_sheet_chars: int = 16000,
        max_evidence_chars: int = 24000,
    ) -> None:
        self.objective = objective
        self.optimization_object = optimization_object
        self.max_sheet_chars = int(max_sheet_chars)
        self.max_evidence_chars = int(max_evidence_chars)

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
        del diagnosis
        if stage_notes is not None:
            inputs = dict(stage_notes)
        else:
            raw_inputs = getattr(ctx, "inputs", None)
            inputs = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
        target_path = str(inputs.get("target_path") or SHEET)
        validate_relative_path(target_path)
        if self.optimization_object is not None and target_path not in (self.optimization_object.get("paths") or ()):
            raise InvalidOperatorOutput(f"Target path {target_path!r} is outside configured optimization_object")
        if candidate.access(target_path) != "editable":
            raise InvalidOperatorOutput(f"Target path {target_path!r} is not editable under Scope")

        sheet_limit = min(self.max_sheet_chars, int(inputs.get("max_sheet_chars", self.max_sheet_chars)))
        ev_limit = min(self.max_evidence_chars, int(inputs.get("max_evidence_chars", self.max_evidence_chars)))
        trace_limit = int(inputs.get("max_trace_chars", 4000))
        max_retries = max(0, int(inputs.get("max_parse_retries", 1)))
        storage_mode = prompt_templates.resolve_storage_mode(
            target_path, str(inputs.get("storage_mode") or "auto")
        )
        header = str(inputs.get("cheatsheet_header") or DEFAULT_CHEATSHEET_HEADER)
        initial_sheet = str(inputs.get("initial_cheatsheet") or "(empty)")

        raw_text = candidate.read_bytes(target_path).decode("utf-8")
        base_prefix, previous_sheet = prompt_templates.extract_current_cheatsheet(
            raw_text,
            storage_mode=storage_mode,
            initial_cheatsheet=initial_sheet,
        )
        if previous_sheet != initial_sheet and len(previous_sheet) > sheet_limit:
            raise ValueError("The current cheatsheet exceeds max_sheet_chars")

        output = inputs.get("output") if isinstance(inputs.get("output"), Mapping) else {}
        question_text = _render_question(inputs.get("question"), output, max(512, ev_limit // 2))
        answer_text = _render_model_answer(output, max_trace_chars=trace_limit, max_chars=max(512, ev_limit // 2))
        step_label = str(inputs.get("step_label") or "")
        previous_answers = list(inputs.get("previous_answers") or ())

        retry_reason = ""
        revised: str | None = None
        for attempt_idx in range(max_retries + 1):
            suffix = "" if attempt_idx == 0 else f"-retry-{attempt_idx}"
            messages = prompt_templates.build_curator_messages(
                previous_cheatsheet=previous_sheet,
                question_text=question_text,
                model_answer_text=answer_text,
                max_sheet_chars=sheet_limit,
                step_label=step_label,
                previous_answers=previous_answers,
                retry_reason=retry_reason,
            )
            if ctx.record is not None:
                ctx.record(f"dc-curator-input{suffix}", {"path": target_path, "messages": messages})
            reply, _ = invoke_worker(
                ctx,
                f"dc-curator-response{suffix}",
                messages=messages,
                error_artifact=f"dc-curator-error{suffix}",
            )
            parsed = prompt_templates.parse_update(reply, sheet_limit)
            if parsed is not None:
                revised = parsed
                break
            retry_reason = "missing complete <cheatsheet>...</cheatsheet> block or exceeded max_sheet_chars"

        if revised is None or revised == previous_sheet:
            if ctx.record is not None:
                ctx.record(
                    "dc-curator-status",
                    {
                        "updated": False,
                        "reason": "unchanged" if revised == previous_sheet else (retry_reason or "invalid_format"),
                    },
                )
            return

        rendered = prompt_templates.render_updated_file(
            base_prefix,
            revised,
            storage_mode=storage_mode,
            header=header,
        )
        candidate.write_bytes(target_path, rendered.encode("utf-8"))
        if ctx.record is not None:
            ctx.record(
                "dc-curator-status",
                {"updated": True, "path": target_path, "storage_mode": storage_mode, "chars": len(revised)},
            )
