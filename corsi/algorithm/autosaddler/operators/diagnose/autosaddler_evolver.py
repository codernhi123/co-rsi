# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler Evolver readonly operator for parent & component composition selection."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar, Literal

from corsi.algorithm.autosaddler import prompt_templates
from corsi.algorithm.autosaddler.operators.diagnose._llm import invoke_validated_json
from corsi.contracts.models import DiagnosisReport, OperatorContext
from corsi.substrate.configuration import fields, integer


def _validate_evolve_output(
    payload: Mapping[str, Any],
    *,
    allowed_candidate_ids: Sequence[str],
    component_source_options: Mapping[str, Sequence[str]],
    enable_composition: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    allowed_set = set(allowed_candidate_ids)
    raw_parents = payload.get("parent_ids")
    if (
        not isinstance(raw_parents, list)
        or not raw_parents
        or any(not isinstance(item, str) or not item for item in raw_parents)
    ):
        return None, "parent_ids must be a nonempty list of candidate IDs"
    if len(set(raw_parents)) != len(raw_parents):
        return None, "parent_ids must contain unique candidate IDs"
    unknown_parents = [cid for cid in raw_parents if cid not in allowed_set]
    if unknown_parents:
        return None, f"parent_ids contains unknown or non-accepted candidates: {unknown_parents}"

    raw_sources = payload.get("component_sources", {})
    if not isinstance(raw_sources, Mapping):
        return None, "component_sources must be a JSON object"
    cleaned_sources: dict[str, str] = {}
    base_parent = raw_parents[0]
    for unit, source_id in raw_sources.items():
        bad_unit = not isinstance(unit, str) or not unit
        bad_source = not isinstance(source_id, str) or not source_id
        if bad_unit or bad_source:
            return None, "component_sources must map nonempty unit paths to candidate IDs"
        if source_id == base_parent:
            continue
        if not enable_composition:
            return None, "composition is disabled; component_sources must be empty"
        allowed_for_unit = component_source_options.get(unit)
        if not allowed_for_unit or source_id not in allowed_for_unit:
            return None, f"component_sources[{unit!r}]={source_id!r} is not in selectable component_source_options"
        cleaned_sources[unit] = source_id

    extra_sources = set(cleaned_sources.values())
    if any(src not in raw_parents for src in extra_sources):
        return None, "every composition source in component_sources must appear in parent_ids"
    if set(raw_parents[1:]) != extra_sources:
        return None, "every additional parent in parent_ids[1:] must supply at least one unit in component_sources"

    rationale = payload.get("rationale")
    if not isinstance(rationale, str) or not rationale.strip():
        return None, "rationale must be a nonempty string"

    return {
        "parent_ids": list(raw_parents),
        "component_sources": cleaned_sources,
        "rationale": rationale.strip(),
    }, None


class AutoSaddlerEvolver:
    """Managed readonly operator selecting base parent and optional composition units."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = False
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    implementation_dependencies = (prompt_templates,)
    retry_safe = False
    train_only_context = True

    @classmethod
    def normalize_config(cls, config: dict[str, Any] | None, *, base_dir: Any) -> dict[str, Any]:
        del base_dir
        cfg = fields(config, {"session_retries": 2})
        integer(cfg.get("session_retries"), "session_retries", 0)
        return cfg

    def __init__(self, session_retries: int = 2) -> None:
        self.session_retries = int(session_retries)

    def run(self, request: Any, ctx: OperatorContext) -> DiagnosisReport:
        req = request if isinstance(request, dict) else {}
        parent = req.get("parent")
        parent_snapshot_id = str(getattr(parent, "snapshot_id", "") or req.get("parent_snapshot_id") or "")
        retries = int(
            req["session_retries"]
            if req.get("session_retries") is not None
            else self.session_retries
        )
        accepted_ids = list(req.get("accepted_candidate_ids") or ())
        comp_options = dict(req.get("component_source_options") or {})
        enable_comp = bool(req.get("enable_composition", True))
        user_msg = prompt_templates.build_evolve_user_prompt(
            iteration=int(req.get("iteration") or 0),
            patch_phase=str(req.get("patch_phase") or "capability"),
            accepted_candidate_ids=accepted_ids,
            component_source_options=comp_options,
            train_case_ids=list(req.get("train_case_ids") or ()),
            history_summary=str(req.get("history_summary") or ""),
            enable_composition=enable_comp,
        )
        validated = invoke_validated_json(
            ctx,
            "autosaddler-evolve",
            prompt_templates.EVOLVE_SYSTEM_PROMPT,
            user_msg,
            max_attempts=retries + 1,
            validator=lambda obj: _validate_evolve_output(
                obj,
                allowed_candidate_ids=accepted_ids,
                component_source_options=comp_options,
                enable_composition=enable_comp,
            ),
        )
        return DiagnosisReport(
            parent_snapshot_id=parent_snapshot_id,
            summary=str(validated.get("rationale") or ""),
            findings=(),
            plan=json.dumps(validated, ensure_ascii=False),
        )
