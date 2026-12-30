# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MIPROv2 GroundedProposer Diagnose operator (dataset summary, program summary, instruction proposal)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from corsi.algorithm.miprov2 import prompt_templates
from corsi.algorithm.miprov2.config import PLAN
from corsi.algorithm.miprov2.demos import strip_demo_block
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport, validate_relative_path
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.shared.evidence import (
    extract_train_item_evidence,
    sanitize_train_report,
    truncate_head_tail,
)
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import ConfigurationError, fields

_ALLOWED_OBJECT_KINDS = frozenset(("instruction", "text"))
_COMPLETE_EARLY_STOP_COUNT = 5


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


def _decode_utf8(files: Mapping[str, Any], path: str) -> str | None:
    entry = files.get(path)
    if entry is None:
        return None
    raw = entry.content if hasattr(entry, "content") else entry
    if not isinstance(raw, (bytes, bytearray)) or b"\0" in raw:
        return None
    try:
        return bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        return None


def _render_item_for_summary(item: Mapping[str, Any], max_item_chars: int) -> str:
    evidence = extract_train_item_evidence(item)
    prompt = str(evidence.get("task_prompt") or "").strip()
    if not prompt:
        raw_input = item.get("public_input")
        if isinstance(raw_input, str):
            prompt = raw_input.strip()
        elif isinstance(raw_input, Mapping):
            prompt = json.dumps(dict(raw_input), ensure_ascii=False, sort_keys=True)
    answer = str(evidence.get("answer") or "").strip()
    parts = []
    if prompt:
        parts.append(f"Input: {prompt}")
    if answer:
        parts.append(f"Sample Output: {answer}")
    return truncate_head_tail("\n".join(parts), max_item_chars, label="item truncated")


def _invoke_messages(ctx, artifact_prefix: str, messages: list[dict[str, str]]) -> str:
    if ctx.record is None:
        raise ValueError("Managed model and artifact capabilities are required")
    ctx.record(f"{artifact_prefix}-input", {"messages": messages})
    reply, _ = invoke_worker(
        ctx,
        f"{artifact_prefix}-response",
        messages=messages,
        error_artifact=f"{artifact_prefix}-error",
    )
    return reply.strip()


def _run_dataset_summary(
    feedback: Mapping[str, Any],
    ctx,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    sanitized = sanitize_train_report(feedback)
    items = sanitized.get("items") or ()
    batch_size = max(1, int(payload.get("view_data_batch_size", 10)))
    max_batches = max(1, int(payload.get("max_summary_batches", 10)))
    max_evidence_chars = max(512, int(payload.get("max_evidence_chars", 24000)))
    per_item_cap = max(256, min(1200, max_evidence_chars // max(1, batch_size)))

    rendered_items: list[str] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        rendered = _render_item_for_summary(item, per_item_cap)
        if rendered:
            rendered_items.append(rendered)
    if not rendered_items:
        return {"schema": PLAN, "mode": "summarize_dataset", "dataset_summary": "", "observations": []}

    observations: list[str] = []
    complete_count = 0
    for batch_idx in range(0, len(rendered_items), batch_size):
        step_num = batch_idx // batch_size
        if step_num >= max_batches:
            break
        chunk_end = batch_idx + batch_size
        chunk = rendered_items[batch_idx:chunk_end]
        examples_text = truncate_head_tail(
            "\n\n".join(f"[{idx + 1}] {entry}" for idx, entry in enumerate(chunk)),
            max_evidence_chars,
            label="batch truncated",
        )
        messages = prompt_templates.build_dataset_descriptor_messages(examples_text, observations)
        reply = _invoke_messages(ctx, f"miprov2-dataset-obs-{step_num}", messages)
        if reply.upper().startswith("COMPLETE"):
            complete_count += 1
            if complete_count >= _COMPLETE_EARLY_STOP_COUNT:
                break
            continue
        if reply:
            observations.append(reply)

    if not observations:
        return {"schema": PLAN, "mode": "summarize_dataset", "dataset_summary": "", "observations": []}

    summary_messages = prompt_templates.build_observation_summarizer_messages(observations)
    summary = _invoke_messages(ctx, "miprov2-dataset-summary", summary_messages)
    return {
        "schema": PLAN,
        "mode": "summarize_dataset",
        "dataset_summary": summary,
        "observations": observations,
    }


def _run_program_description(
    snapshot,
    ctx,
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    target_paths: Sequence[str] = payload.get("target_paths") or ()
    prompt_files: dict[str, str] = {}
    for path in target_paths:
        text = _decode_utf8(snapshot.files, path)
        if text is not None:
            prompt_files[path] = strip_demo_block(text)
    if not prompt_files:
        return {"schema": PLAN, "mode": "describe_program", "program_summary": ""}

    demos_text = str(payload.get("demos_text") or "")
    messages = prompt_templates.build_program_description_messages(prompt_files, demos_text)
    summary = _invoke_messages(ctx, "miprov2-program-summary", messages)
    return {
        "schema": PLAN,
        "mode": "describe_program",
        "program_summary": summary,
    }


def _run_propose_instruction(ctx, payload: Mapping[str, Any]) -> dict[str, Any]:
    target_path = str(payload.get("target_path") or "")
    basic_instruction = str(payload.get("basic_instruction") or "").strip()
    if not target_path or not basic_instruction:
        raise InvalidOperatorOutput("MIPROv2 instruction proposal requires target_path and basic_instruction")
    tip_name = str(payload.get("tip_name") or "none")
    tip_text = str(payload.get("tip_text") or prompt_templates.TIPS.get(tip_name, ""))
    prior_candidates = [str(item) for item in (payload.get("prior_candidates") or ()) if isinstance(item, str)]
    messages = prompt_templates.build_instruction_proposal_messages(
        basic_instruction=basic_instruction,
        target_path=target_path,
        dataset_summary=str(payload.get("dataset_summary") or ""),
        program_summary=str(payload.get("program_summary") or ""),
        task_demos_text=str(payload.get("task_demos_text") or ""),
        tip_text=tip_text,
        prior_candidates=prior_candidates,
    )
    raw = _invoke_messages(ctx, f"miprov2-propose-{payload.get('candidate_index', 0)}", messages)
    cleaned = prompt_templates.strip_instruction_prefix(raw)
    if not cleaned:
        cleaned = basic_instruction
    return {
        "schema": PLAN,
        "mode": "propose_instruction",
        "target_path": target_path,
        "tip": tip_name,
        "instruction": cleaned,
    }


class MIPROv2Proposer(DiagnoseOperator):
    """GroundedProposer and DatasetSummaryGenerator wrapped as a managed Diagnose operator."""

    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    required_capabilities = ("model",)
    train_only_context = True
    provided_plan_formats = (PLAN,)

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(
            config or {},
            dict(
                modules=None,
                optimization_object=None,
                history_enabled=False,
            ),
        )
        result["optimization_object"] = _normalize_optimization_object(result.get("optimization_object"))
        return result

    def __init__(
        self,
        modules: dict | None = None,
        optimization_object: dict | None = None,
        history_enabled: bool = False,
    ) -> None:
        self.modules = modules
        self.optimization_object = optimization_object
        self.history_enabled = bool(history_enabled)

    def run(self, request, ctx) -> DiagnosisReport:
        notes = dict(getattr(request, "stage_notes", None) or {})
        return self.diagnose(request.parent, request.rollout, ctx, stage_notes=notes)

    @staticmethod
    def diagnose(snapshot, feedback, ctx, *, stage_notes=None):
        raw_inputs = stage_notes if stage_notes is not None else getattr(ctx, "inputs", None)
        payload = raw_inputs.get("miprov2") if isinstance(raw_inputs, Mapping) else None
        if not isinstance(payload, Mapping):
            raise InvalidOperatorOutput("MIPROv2Proposer requires stage_notes['miprov2'] payload")
        mode = str(payload.get("mode") or "")
        if mode == "summarize_dataset":
            result = _run_dataset_summary(feedback, ctx, payload)
        elif mode == "describe_program":
            result = _run_program_description(snapshot, ctx, payload)
        elif mode == "propose_instruction":
            result = _run_propose_instruction(ctx, payload)
        else:
            raise InvalidOperatorOutput(f"Unsupported MIPROv2Proposer mode: {mode!r}")

        return DiagnosisReport(
            parent_snapshot_id=snapshot.snapshot_id,
            summary=json.dumps(result, ensure_ascii=False),
            plan=PLAN,
        )
