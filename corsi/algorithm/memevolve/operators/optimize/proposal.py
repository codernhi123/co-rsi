# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Phase 2 & 3 MemEvolve Generator Optimize operator (LiteAgent Rail code + declarative compat)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import Any

from corsi.algorithm.memevolve import prompt_templates, validator
from corsi.algorithm.memevolve.policy import (
    AGENT_CONFIG_PATH,
    MEMORY,
    POLICY,
    RAIL_NAME,
    RAIL_PATH,
    STORE_PATH,
    valid_memory,
    valid_policy,
)
from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, EditReceipt, EditTask, validate_relative_path
from corsi.orchestration.operator.shared.evidence import truncate_head_tail
from corsi.orchestration.operator.shared.structured_prompt import invoke
from corsi.orchestration.worker_capability import invoke_worker
from corsi.substrate.configuration import ConfigurationError, fields, integer, text

_ALLOWED_OBJECT_KINDS = frozenset(("code", "config", "harness", "instruction", "text"))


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


def _extract_diagnosis_text(diagnosis: Any) -> str:
    if diagnosis is None:
        return ""
    summary = getattr(diagnosis, "summary", None)
    if isinstance(summary, str) and summary.strip():
        try:
            parsed = json.loads(summary)
        except ValueError:
            return summary.strip()
        if isinstance(parsed, dict) and isinstance(parsed.get("report"), str):
            return parsed["report"].strip()
        return summary.strip()
    if isinstance(diagnosis, Mapping) and isinstance(diagnosis.get("report"), str):
        return diagnosis["report"].strip()
    return str(diagnosis).strip()


def _parse_json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _read_optional_text(candidate, path: str, fallback: str) -> str:
    try:
        return candidate.read_bytes(path).decode("utf-8")
    except (FileNotFoundError, KeyError, UnicodeDecodeError):
        return fallback


class MemEvolveGenerator(OptimizeOperator):
    """Evolve LiteAgent Python Memory Rail architectures or legacy declarative memory files."""

    implementation_dependencies = (prompt_templates, validator)
    required_capabilities = ("model",)
    train_only_context = True

    @staticmethod
    def normalize_config(config, *, base_dir):
        result = fields(
            dict(config or {}),
            dict(
                objective="Meta-evolve Agent memory architecture and distilled memory store from Train evidence.",
                optimization_object=None,
                max_fix_attempts=2,
                max_evidence_chars=24000,
                max_trace_chars=3000,
                max_memory_entries=64,
            ),
        )
        text(result.get("objective"), "objective")
        normalized_object = _normalize_optimization_object(result.get("optimization_object"))
        if normalized_object is None:
            result.pop("optimization_object", None)
        else:
            result["optimization_object"] = normalized_object
        integer(result.get("max_fix_attempts"), "max_fix_attempts", 0)
        integer(result.get("max_evidence_chars"), "max_evidence_chars", 512)
        integer(result.get("max_trace_chars"), "max_trace_chars", 256)
        integer(result.get("max_memory_entries"), "max_memory_entries", 1)
        return result

    def __init__(
        self,
        objective: str = "Meta-evolve Agent memory architecture and distilled memory store from Train evidence.",
        optimization_object: dict | None = None,
        max_fix_attempts: int = 2,
        max_evidence_chars: int = 24000,
        max_trace_chars: int = 3000,
        max_memory_entries: int = 64,
    ) -> None:
        self.objective = objective
        self.optimization_object = optimization_object
        self.max_fix_attempts = int(max_fix_attempts)
        self.max_evidence_chars = int(max_evidence_chars)
        self.max_trace_chars = int(max_trace_chars)
        self.max_memory_entries = int(max_memory_entries)

    @staticmethod
    def _optimize_declarative(candidate, diagnosis, ctx, inputs: Mapping[str, Any]) -> None:
        memory = json.loads(candidate.read_bytes(MEMORY))
        policy = json.loads(candidate.read_bytes(POLICY))
        diagnosis_text = _extract_diagnosis_text(diagnosis)
        content_payload: dict[str, Any] = dict(entries=memory, train=inputs.get("train"))
        if diagnosis_text:
            content_payload["analysis"] = diagnosis_text[:2000]
        updated = invoke(
            ctx,
            "memory-content",
            (
                "Distill reusable reasoning guidance from public Train evidence. Return a JSON list of at most 32 "
                "nonempty strings (512 characters each). Preserve useful prior guidance. Do not store task answers."
            ),
            content_payload,
        )
        entries = _parse_json(updated)
        if not valid_memory(entries):
            ctx.record("proposal", dict(mode="declarative", reason="invalid_memory"))
            return
        arch_payload: dict[str, Any] = dict(
            entries=entries,
            policy=policy,
            train=inputs.get("train"),
            slot=inputs.get("slot"),
        )
        if diagnosis_text:
            arch_payload["analysis"] = diagnosis_text[:2000]
        proposed = invoke(
            ctx,
            "memory-architecture",
            (
                "Identify retrieval bottlenecks and choose a different retrieval policy for this memory. Return only "
                'a JSON object with ranking ("overlap", "phrase", or "recent") and integer limit (1 through 8).'
            ),
            arch_payload,
        )
        revised = _parse_json(proposed)
        if not valid_policy(revised) or revised == policy:
            ctx.record("proposal", dict(mode="declarative", reason="invalid_or_unchanged_policy"))
            return
        for path, value in ((MEMORY, entries), (POLICY, revised)):
            candidate.write_bytes(path, (json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n").encode())
        ctx.record("proposal", dict(mode="declarative", reason="applied", system_name=""))

    def _optimize_provider_code(self, candidate, diagnosis, ctx, inputs: Mapping[str, Any]) -> None:
        rail_path = str(inputs.get("rail_path") or RAIL_PATH)
        store_path = str(inputs.get("store_path") or STORE_PATH)
        agent_cfg_path = str(inputs.get("agent_config_path") or AGENT_CONFIG_PATH)
        slot = int(inputs.get("slot", 0))
        creativity = float(inputs.get("creativity_index", 0.5))
        clear_storage = bool(inputs.get("clear_storage_per_round", True))
        existing_systems = list(inputs.get("existing_systems") or ())
        max_fixes = max(0, int(inputs.get("max_fix_attempts", self.max_fix_attempts)))
        max_entries = min(self.max_memory_entries, int(inputs.get("max_memory_entries", self.max_memory_entries)))
        ev_limit = min(self.max_evidence_chars, int(inputs.get("max_evidence_chars", self.max_evidence_chars)))
        trace_limit = min(self.max_trace_chars, int(inputs.get("max_trace_chars", self.max_trace_chars)))

        current_code = _read_optional_text(candidate, rail_path, validator.DEFAULT_MEMORY_RAIL_TEMPLATE)
        prior_store_text = (
            '{"schema_version": 1, "entries": [], "metadata": {}}'
            if clear_storage
            else _read_optional_text(candidate, store_path, '{"schema_version": 1, "entries": [], "metadata": {}}')
        )
        evidence_text = prompt_templates.format_train_evidence(
            list(inputs.get("train") or ()),
            max_trace_chars=trace_limit,
            max_evidence_chars=max(2000, ev_limit // 2),
        )
        analysis_report = _extract_diagnosis_text(diagnosis)

        messages = prompt_templates.build_provider_generation_messages(
            analysis_report=truncate_head_tail(analysis_report, max(2000, ev_limit // 3), label="analysis truncated"),
            current_code=truncate_head_tail(current_code, max(4000, ev_limit // 2), label="code truncated"),
            memory_preview=truncate_head_tail(prior_store_text, max(1000, ev_limit // 4), label="memory truncated"),
            train_evidence=evidence_text,
            creativity_index=creativity,
            slot=slot,
            existing_systems=existing_systems,
            store_path=store_path,
            max_memory_entries=max_entries,
            clear_storage=clear_storage,
        )
        ctx.record(f"memevolve-generate-slot-{slot}-input", {"messages": messages})
        reply_text, _ = invoke_worker(
            ctx,
            f"memevolve-generate-slot-{slot}-response",
            messages=messages,
            error_artifact=f"memevolve-generate-slot-{slot}-error",
        )
        parsed = prompt_templates.parse_provider_generation(str(reply_text or ""))
        if parsed is None:
            ctx.record("proposal", dict(mode="provider_code", reason="unparseable_generation", issues=["parse_failed"]))
            return

        system_name = str(parsed.get("system_name") or f"evolved_memory_slot_{slot}").strip()
        design_summary = str(parsed.get("design_summary") or "").strip()
        code = str(parsed.get("provider_code") or "")
        store_raw = parsed.get("memory_store")
        if store_raw is None:
            store_raw = _parse_json(prior_store_text) or {"schema_version": 1, "entries": [], "metadata": {}}

        issues = validator.validate_provider_code(code)
        repairs_used = 0
        while issues and repairs_used < max_fixes:
            repairs_used += 1
            repair_messages = prompt_templates.build_repair_messages(
                failed_code=code,
                issues=issues,
                store_path=store_path,
            )
            ctx.record(f"memevolve-repair-slot-{slot}-try-{repairs_used}-input", {"messages": repair_messages})
            fix_text, _ = invoke_worker(
                ctx,
                f"memevolve-repair-slot-{slot}-try-{repairs_used}-response",
                messages=repair_messages,
                error_artifact=f"memevolve-repair-slot-{slot}-try-{repairs_used}-error",
            )
            fixed = prompt_templates.parse_repair_code(str(fix_text or ""))
            if fixed is None:
                break
            code = fixed
            issues = validator.validate_provider_code(code)

        if issues:
            ctx.record(
                "proposal",
                dict(
                    mode="provider_code",
                    reason="static_validation_failed",
                    system_name=system_name,
                    repairs_used=repairs_used,
                    issues=issues,
                ),
            )
            return

        store_obj, store_issues = validator.validate_memory_store(store_raw, max_entries=max_entries)
        if store_obj is None:
            ctx.record(
                "proposal",
                dict(
                    mode="provider_code",
                    reason="invalid_memory_store",
                    system_name=system_name,
                    issues=store_issues,
                ),
            )
            return

        try:
            agent_yaml = candidate.read_bytes(agent_cfg_path)
            derived_rail_name = PurePosixPath(rail_path).stem or RAIL_NAME
            updated_agent_yaml = validator.ensure_memory_rail_enabled(agent_yaml, rail_name=derived_rail_name)
        except (FileNotFoundError, KeyError, ValueError) as exc:
            ctx.record(
                "proposal",
                dict(mode="provider_code", reason="invalid_agent_config", issues=[str(exc)]),
            )
            return

        normalized_code = code if code.endswith("\n") else (code + "\n")
        serialized_store = json.dumps(store_obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        candidate.write_bytes(rail_path, normalized_code.encode("utf-8"))
        candidate.write_bytes(store_path, serialized_store.encode("utf-8"))
        candidate.write_bytes(agent_cfg_path, updated_agent_yaml)
        ctx.record(
            "proposal",
            dict(
                mode="provider_code",
                reason="applied",
                system_name=system_name,
                design_summary=design_summary[:400],
                repairs_used=repairs_used,
                entry_count=len(store_obj.get("entries", ())),
            ),
        )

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
        if stage_notes is not None:
            inputs = dict(stage_notes)
        else:
            raw_inputs = getattr(ctx, "inputs", None)
            inputs = dict(raw_inputs) if isinstance(raw_inputs, Mapping) else {}
        mode = str(inputs.get("mode") or "declarative")
        if mode == "declarative":
            self._optimize_declarative(candidate, diagnosis, ctx, inputs)
            return
        self._optimize_provider_code(candidate, diagnosis, ctx, inputs)


# Backward-compatible alias for legacy Recipes referencing MemoryProposal directly
MemoryProposal = MemEvolveGenerator
