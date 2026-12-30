# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Phase 1 MemEvolve Analyzer Diagnose operator (PROVIDE / TAKE-IN / MANAGEMENT)."""

from __future__ import annotations

import json
from collections.abc import Mapping

from corsi.algorithm.memevolve import prompt_templates, validator
from corsi.algorithm.memevolve.policy import MEMORY, POLICY, RAIL_PATH, STORE_PATH
from corsi.contracts.interfaces import DiagnoseOperator
from corsi.contracts.models import DiagnosisReport
from corsi.orchestration.operator.shared.evidence import truncate_head_tail
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import fields, integer

PLAN = "memevolve-analysis"


def _read_text(snapshot, path: str, fallback: str = "") -> str:
    files = getattr(snapshot, "files", None)
    if not isinstance(files, Mapping):
        return fallback
    entry = files.get(path)
    if entry is None:
        return fallback
    raw = entry.content if hasattr(entry, "content") else entry
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("utf-8", errors="replace")
    return fallback


class MemEvolveAnalyzer(DiagnoseOperator):
    """Reverse-engineer current memory architecture and Train evidence into structured insights."""

    implementation_dependencies = (prompt_templates, validator)
    required_capabilities = ("model",)
    train_only_context = True
    provided_plan_formats = (PLAN,)

    @staticmethod
    def normalize_config(config, *, base_dir):
        result = fields(
            dict(config or {}),
            dict(
                max_evidence_chars=24000,
                max_trace_chars=3000,
            ),
        )
        integer(result.get("max_evidence_chars"), "max_evidence_chars", 512)
        integer(result.get("max_trace_chars"), "max_trace_chars", 256)
        return result

    def __init__(self, max_evidence_chars: int = 24000, max_trace_chars: int = 3000) -> None:
        self.max_evidence_chars = int(max_evidence_chars)
        self.max_trace_chars = int(max_trace_chars)

    def run(self, request, ctx) -> DiagnosisReport:
        notes = dict(getattr(request, "stage_notes", None) or {})
        return self.diagnose(request.parent, request.rollout, ctx, stage_notes=notes)

    def diagnose(self, parent, rollout, ctx, *, stage_notes=None) -> DiagnosisReport:
        del rollout
        if stage_notes is not None:
            inputs = dict(stage_notes)
        else:
            raw_inputs = getattr(ctx, "inputs", None)
            inputs = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
        mode = str(inputs.get("mode") or "provider_code")
        slot = int(inputs.get("slot", 0))
        existing_systems = list(inputs.get("existing_systems") or ())
        train_items = list(inputs.get("train") or ())
        ev_limit = min(self.max_evidence_chars, int(inputs.get("max_evidence_chars", self.max_evidence_chars)))
        trace_limit = min(self.max_trace_chars, int(inputs.get("max_trace_chars", self.max_trace_chars)))

        if mode == "declarative":
            current_impl = _read_text(parent, POLICY, '{"ranking": "overlap", "limit": 2}')
            memory_preview = _read_text(parent, MEMORY, "[]")
        else:
            rail_path = str(inputs.get("rail_path") or RAIL_PATH)
            store_path = str(inputs.get("store_path") or STORE_PATH)
            current_impl = _read_text(parent, rail_path, validator.DEFAULT_MEMORY_RAIL_TEMPLATE)
            memory_preview = _read_text(parent, store_path, '{"schema_version": 1, "entries": []}')

        current_impl = truncate_head_tail(current_impl, max(2000, ev_limit // 2), label="implementation truncated")
        memory_preview = truncate_head_tail(memory_preview, max(1000, ev_limit // 4), label="memory truncated")
        evidence_text = prompt_templates.format_train_evidence(
            train_items,
            max_trace_chars=trace_limit,
            max_evidence_chars=max(2000, ev_limit // 2),
        )
        messages = prompt_templates.build_analysis_messages(
            mode=mode,
            current_implementation=current_impl,
            memory_preview=memory_preview,
            train_evidence=evidence_text,
            slot=slot,
            existing_systems=existing_systems,
        )
        ctx.record(f"memevolve-analyze-slot-{slot}-input", {"messages": messages})
        reply_text, _ = invoke_worker(
            ctx,
            f"memevolve-analyze-slot-{slot}-response",
            messages=messages,
            error_artifact=f"memevolve-analyze-slot-{slot}-error",
        )
        analysis_text = str(reply_text or "").strip()
        ctx.record(
            "memevolve-analysis",
            {
                "mode": mode,
                "slot": slot,
                "chars": len(analysis_text),
                "ready": "READY_TO_GENERATE" in analysis_text,
            },
        )
        payload = json.dumps(
            {
                "mode": mode,
                "slot": slot,
                "report": analysis_text,
            },
            ensure_ascii=False,
        )
        return DiagnosisReport(
            parent_snapshot_id=str(getattr(parent, "snapshot_id", "root")),
            summary=payload,
            plan=PLAN,
        )
